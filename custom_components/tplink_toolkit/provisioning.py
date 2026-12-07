"""Bluetooth sessions and the handover to the TP-Link integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from kasa.exceptions import KasaException

from .const import DOMAIN, TPLINK_DOMAIN
from .kasa_ble import BleSetupSession, open_session

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.config_entries import ConfigFlowResult
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

#: The TP-Link flow may not reach a device that has only just joined Wi-Fi.
_HANDOVER_ATTEMPTS = 3
_HANDOVER_RETRY_DELAY = 5.0
#: Tapo devices serve their local API over HTTP.
_LOCAL_API_PORT = 80
_REACHABLE_TIMEOUT = 45.0
_REACHABLE_INTERVAL = 2.0
_CONNECT_TIMEOUT = 3.0


class DeviceNotReachableError(KasaException):
    """No connectable Bluetooth adapter or proxy can reach the device."""


class Handover(StrEnum):
    """Outcome of handing a device to the TP-Link integration."""

    ADDED = "added"
    NEEDS_INPUT = "needs_input"
    ALREADY_CONFIGURED = "already_configured"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class HandoverResult:
    """Outcome of the handover, with the TP-Link flow left open for input."""

    outcome: Handover
    flow_id: str | None = None


#: Measured on an L430C: a login right after the previous session ended is
#: rejected once (then retried); after 5 s it always succeeded.
_SESSION_GAP = 5.0


@dataclass(slots=True)
class _Slot:
    """Serialises sessions with one device and spaces them out."""

    lock: asyncio.Lock
    ended: float | None = None


def _slot(hass: HomeAssistant, address: str) -> _Slot:
    slots: dict[str, _Slot] = hass.data.setdefault(DOMAIN, {})
    return slots.setdefault(address, _Slot(asyncio.Lock()))


@asynccontextmanager
async def setup_session(
    hass: HomeAssistant, address: str, *, auth_hash: bytes | None = None
) -> AsyncIterator[BleSetupSession]:
    """Connect through any adapter or proxy in range and yield a logged-in session.

    Sessions with the same device are serialised, as the device serves one
    connection at a time, and start at least ``_SESSION_GAP`` after the last.
    """
    address = address.upper()
    slot = _slot(hass, address)
    async with slot.lock:
        if slot.ended is not None:
            await asyncio.sleep(max(0.0, slot.ended + _SESSION_GAP - hass.loop.time()))
        started = hass.loop.time()
        _LOGGER.debug(
            "Bluetooth session with %s, %s login",
            address,
            "account" if auth_hash else "setup",
        )
        try:
            async with _session(hass, address, auth_hash) as session:
                _LOGGER.debug("Logged in to %s after %.1f s", address, hass.loop.time() - started)
                yield session
        finally:
            slot.ended = hass.loop.time()
            _LOGGER.debug("Bluetooth session with %s ended", address)


@asynccontextmanager
async def _session(
    hass: HomeAssistant, address: str, auth_hash: bytes | None
) -> AsyncIterator[BleSetupSession]:
    device = async_ble_device_from_address(hass, address, connectable=True)
    if device is None:
        msg = f"No Bluetooth adapter or proxy can reach {address}"
        raise DeviceNotReachableError(msg)
    try:
        client = await establish_connection(BleakClientWithServiceCache, device, address)
    except BleakError as ex:
        msg = f"Could not connect to {address}: {ex}"
        raise DeviceNotReachableError(msg) from ex
    try:
        async with open_session(client, auth_hash=auth_hash) as session:
            yield session
    finally:
        # The device may drop the link once it is on Wi-Fi; that is fine.
        with contextlib.suppress(BleakError, TimeoutError):
            await client.disconnect()


async def async_add_to_tplink(hass: HomeAssistant, host: str) -> HandoverResult:
    """Start the TP-Link integration's setup for *host*.

    If the TP-Link flow asks for more input, e.g. account credentials, it is
    left open and returned so the user can continue there.
    """
    if not await _async_wait_reachable(host):
        _LOGGER.warning("%s did not become reachable for the TP-Link setup", host)
        return HandoverResult(Handover.FAILED)
    flow_manager = hass.config_entries.flow
    flow = await flow_manager.async_init(TPLINK_DOMAIN, context={"source": SOURCE_USER})
    if flow["type"] != FlowResultType.FORM or flow.get("step_id") != "user":
        _LOGGER.warning("Unexpected TP-Link setup step: %s", flow)
        if flow["type"] in (FlowResultType.FORM, FlowResultType.SHOW_PROGRESS):
            flow_manager.async_abort(flow["flow_id"])
        return HandoverResult(Handover.FAILED)

    # Unless the flow is handed to the user or finished, abort it on every way
    # out, including errors and cancellation, so no hidden TP-Link flow is left.
    keep_flow = False
    try:
        for attempt in range(_HANDOVER_ATTEMPTS):
            result = await flow_manager.async_configure(flow["flow_id"], {CONF_HOST: host})
            if (outcome := _classify(host, result)) is None:
                # Still on the address form: the device was not reachable yet.
                if attempt + 1 < _HANDOVER_ATTEMPTS:
                    await asyncio.sleep(_HANDOVER_RETRY_DELAY)
                continue
            # A flow left for the user stays; a finished one is gone already.
            keep_flow = outcome is Handover.NEEDS_INPUT or result["type"] in (
                FlowResultType.CREATE_ENTRY,
                FlowResultType.ABORT,
            )
            if outcome is Handover.NEEDS_INPUT:
                return HandoverResult(outcome, result["flow_id"])
            return HandoverResult(outcome)
        return HandoverResult(Handover.FAILED)
    finally:
        if not keep_flow:
            with contextlib.suppress(UnknownFlow):
                flow_manager.async_abort(flow["flow_id"])


async def _async_wait_reachable(host: str) -> bool:
    """Wait until the device accepts connections on its local API port.

    The TP-Link flow treats an unreachable device as one that needs account
    credentials, so it must not start before the device is on the network.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _REACHABLE_TIMEOUT
    while True:
        try:
            async with asyncio.timeout(_CONNECT_TIMEOUT):
                _reader, writer = await asyncio.open_connection(host, _LOCAL_API_PORT)
        except OSError, TimeoutError:
            if loop.time() + _REACHABLE_INTERVAL > deadline:
                return False
            await asyncio.sleep(_REACHABLE_INTERVAL)
            continue
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        return True


def _classify(host: str, result: ConfigFlowResult) -> Handover | None:
    """Map a TP-Link flow result to an outcome; None means retry."""
    if result["type"] == FlowResultType.CREATE_ENTRY:
        return Handover.ADDED
    if result["type"] == FlowResultType.ABORT:
        if result.get("reason") == "already_configured":
            return Handover.ALREADY_CONFIGURED
        _LOGGER.warning("TP-Link setup of %s aborted: %s", host, result.get("reason"))
        return Handover.FAILED
    if result["type"] != FlowResultType.FORM:
        return Handover.FAILED
    if result.get("step_id") == "user" and result.get("errors"):
        return None
    return Handover.NEEDS_INPUT

"""Restart a device over Wi-Fi, falling back to Bluetooth, or reset it."""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError
from kasa.exceptions import KasaException, _ConnectionError
from kasa.exceptions import TimeoutError as KasaTimeoutError

from .ble_link import find_ble_address, login_secret
from .const import DOMAIN
from .provisioning import setup_session

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from kasa.smart import SmartDevice

    from .target import TplinkTarget

_LOGGER = logging.getLogger(__name__)


class RebootRoute(StrEnum):
    """How the restart reached the device."""

    WIFI = "wifi"
    BLUETOOTH = "bluetooth"


async def async_reboot(hass: HomeAssistant, target: TplinkTarget, delay: int) -> RebootRoute:
    """Restart the device; try Bluetooth when Wi-Fi does not reach it.

    Bluetooth helps when the device is powered but its Wi-Fi hangs, or it lost
    its network. It needs an adapter or proxy in range; a device bound to a
    TP-Link account logs in with the hash its TP-Link entry stores.
    """
    try:
        await target.device.reboot(delay)
    except KasaException as wifi_error:
        _LOGGER.info(
            "Wi-Fi restart of %s failed (%s), trying Bluetooth", target.device.alias, wifi_error
        )
        address = find_ble_address(hass, target.registry_device_id, target.device)
        if address is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="reboot_unreachable",
                translation_placeholders={"error": str(wifi_error)},
            ) from wifi_error
        try:
            await _reboot_at(hass, target, address, delay)
        except KasaException as ble_error:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="reboot_failed",
                translation_placeholders={"wifi": str(wifi_error), "bluetooth": str(ble_error)},
            ) from ble_error
        return RebootRoute.BLUETOOTH
    return RebootRoute.WIFI


async def async_reboot_bluetooth(hass: HomeAssistant, target: TplinkTarget, delay: int) -> None:
    """Restart the device over Bluetooth only, e.g. when its Wi-Fi hangs."""
    address = find_ble_address(hass, target.registry_device_id, target.device)
    if address is None:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_bluetooth")
    try:
        await _reboot_at(hass, target, address, delay)
    except KasaException as ex:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="device_error",
            translation_placeholders={"error": str(ex)},
        ) from ex


async def async_factory_reset(device: SmartDevice) -> None:
    """Erase the device over Wi-Fi.

    The device may erase itself without answering, so a lost connection or a
    timeout counts as success, and nothing is retried.
    """
    try:
        await device.protocol.query({"device_reset": None}, retry_count=0)
    except (_ConnectionError, KasaTimeoutError) as ex:
        _LOGGER.debug("No answer to device_reset, assuming it worked: %s", ex)
    except KasaException as ex:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="device_error",
            translation_placeholders={"error": str(ex)},
        ) from ex


async def _reboot_at(hass: HomeAssistant, target: TplinkTarget, address: str, delay: int) -> None:
    secret = login_secret(hass, target.entry, address)
    async with setup_session(hass, address, auth_hash=secret) as session:
        await session.reboot(delay)

"""Restart a device over Wi-Fi, falling back to Bluetooth, or reset it."""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from kasa.exceptions import KasaException, _ConnectionError
from kasa.exceptions import TimeoutError as KasaTimeoutError

from .ble_link import find_ble_address, login_secret, stored_ble_address
from .const import DOMAIN
from .provisioning import setup_session

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import device_registry as dr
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
            await _reboot_at(hass, target.entry, address, delay)
        except KasaException as ble_error:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="reboot_failed",
                translation_placeholders={"wifi": str(wifi_error), "bluetooth": str(ble_error)},
            ) from ble_error
        return RebootRoute.BLUETOOTH
    return RebootRoute.WIFI


async def async_reboot_bluetooth(
    hass: HomeAssistant, device: dr.DeviceEntry, entry: ConfigEntry, delay: int
) -> None:
    """Restart a TP-Link device over Bluetooth only, e.g. when its Wi-Fi hangs.

    This works without the TP-Link entry being loaded, as after a restart of
    Home Assistant while the device's Wi-Fi hangs, once the Bluetooth address
    is stored on the device; finding it the first time needs the loaded entry.
    """
    address = stored_ble_address(device)
    if address is None and entry.state is ConfigEntryState.LOADED:
        address = find_ble_address(hass, device.id, entry.runtime_data.parent_coordinator.device)
    if address is None:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_bluetooth")
    try:
        await _reboot_at(hass, entry, address, delay)
    except KasaException as ex:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="device_error",
            translation_placeholders={"error": str(ex)},
        ) from ex


async def async_factory_reset(device: SmartDevice) -> None:
    """Erase the device over Wi-Fi.

    The device may erase itself without answering, so once it has answered a
    request just before, a lost connection or a timeout on the reset counts as
    success. The reset itself is not retried.
    """
    try:
        # An unreachable device fails here, before anything is assumed.
        await device.protocol.query({"get_device_info": None})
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


async def _reboot_at(hass: HomeAssistant, entry: ConfigEntry, address: str, delay: int) -> None:
    secret = login_secret(hass, entry, address)
    async with setup_session(hass, address, auth_hash=secret) as session:
        await session.reboot(delay)

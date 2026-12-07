"""Find the Bluetooth side of a device set up in the TP-Link integration.

Tapo devices keep their onboarding Bluetooth service after setup. A device's
Bluetooth address is remembered on its registry entry as a Bluetooth
connection; until then it is looked up in Home Assistant's Bluetooth cache by
the advertised name (``<model>_<last four hex digits of the Wi-Fi MAC>``) or by
the address one above the Wi-Fi MAC, which is how all observed devices are
numbered.
"""

from __future__ import annotations

import base64
import binascii
import logging
from typing import TYPE_CHECKING

from homeassistant.components.bluetooth import (
    async_discovered_service_info,
    async_last_service_info,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr

from .const import TPLINK_DOMAIN
from .kasa_ble import SERVICE_UUID, BleAdvertisement

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from kasa.smart import SmartDevice

_LOGGER = logging.getLogger(__name__)

_CREDENTIALS_HASH = "credentials_hash"
_AUTH_HASH_LEN = 32
#: Observed on every L430C: Bluetooth MAC = Wi-Fi MAC + 2.
_BLE_MAC_OFFSET = 2


def _mac_digits(mac: str) -> str:
    return "".join(ch for ch in mac.upper() if ch in "0123456789ABCDEF")


def _offset_mac(mac: str, offset: int) -> str | None:
    digits = _mac_digits(mac)
    if len(digits) != 12:  # noqa: PLR2004 - six bytes
        return None
    value = (int(digits, 16) + offset) % (1 << 48)
    raw = f"{value:012X}"
    return ":".join(raw[i : i + 2] for i in range(0, 12, 2))


def auth_hash_for(entry: ConfigEntry) -> bytes | None:
    """Return the Bluetooth login secret of a bound device, if the entry has it.

    The TP-Link integration stores the KLAP local authentication hash, which is
    also the Bluetooth login secret of a device bound to that account.
    """
    stored = entry.data.get(_CREDENTIALS_HASH)
    if not isinstance(stored, str):
        return None
    try:
        secret = base64.b64decode(stored, validate=True)
    except binascii.Error, ValueError:
        return None
    return secret if len(secret) == _AUTH_HASH_LEN else None


def stored_ble_address(device: dr.DeviceEntry) -> str | None:
    """Return the Bluetooth address remembered on the registry device."""
    for kind, value in device.connections:
        if kind == dr.CONNECTION_BLUETOOTH:
            return value.upper()
    return None


def login_secret(hass: HomeAssistant, entry: ConfigEntry, address: str) -> bytes | None:
    """Return the secret to log in to the device at *address* with.

    A device set up without the Tapo app is not bound to an account and only
    accepts the setup login, even when its TP-Link entry stores account
    credentials; it does not reject the account login but stops answering.
    The advertisement tells which one applies.
    """
    info = async_last_service_info(hass, address, connectable=True)
    if info is not None and SERVICE_UUID in info.service_data:
        advertisement = BleAdvertisement.from_service_data(info.service_data[SERVICE_UUID])
        if not advertisement.is_bound:
            return None
    return auth_hash_for(entry)


def find_ble_address(
    hass: HomeAssistant, registry_device_id: str, device: SmartDevice
) -> str | None:
    """Return the device's Bluetooth address and remember it on the registry entry."""
    registry = dr.async_get(hass)
    entry = registry.async_get(registry_device_id)
    # Child entries have no connections and no Bluetooth side of their own.
    if not isinstance(entry, dr.DeviceEntry):
        return None
    if (address := stored_ble_address(entry)) is not None:
        return address

    wifi_mac = device.mac
    expected_address = _offset_mac(wifi_mac, _BLE_MAC_OFFSET)
    expected_name = f"{device.model}_{_mac_digits(wifi_mac)[-4:]}"
    for info in async_discovered_service_info(hass, connectable=True):
        if SERVICE_UUID not in info.service_data:
            continue
        if info.address.upper() == expected_address or info.name == expected_name:
            address = info.address.upper()
            _add_bluetooth_connection(registry, entry, address)
            _LOGGER.debug("Found %s over Bluetooth at %s", entry.name, address)
            return address
    return None


def remember_ble_address(hass: HomeAssistant, wifi_mac: str, ble_address: str) -> None:
    """Store the Bluetooth address on the registry entry with this Wi-Fi MAC."""
    if (entry := tplink_device_by_mac(hass, wifi_mac)) is not None:
        _add_bluetooth_connection(dr.async_get(hass), entry, ble_address.upper())


def tplink_entry_for_ble(hass: HomeAssistant, ble_address: str) -> ConfigEntry | None:
    """Return the TP-Link entry whose device has this Bluetooth address stored."""
    registry = dr.async_get(hass)
    connection = (dr.CONNECTION_BLUETOOTH, ble_address.upper())
    for entry in hass.config_entries.async_entries(TPLINK_DOMAIN):
        if registry.async_get_device_by_connection(connection, entry.entry_id) is not None:
            return entry
    return None


def is_online_in_tplink(entry: ConfigEntry) -> bool:
    """Return whether the TP-Link entry currently reaches its device."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    coordinator = getattr(entry.runtime_data, "parent_coordinator", None)
    return bool(getattr(coordinator, "last_update_success", False))


def tplink_device_by_mac(hass: HomeAssistant, wifi_mac: str) -> dr.DeviceEntry | None:
    """Return the TP-Link integration's device with this Wi-Fi MAC, if any."""
    registry = dr.async_get(hass)
    connection = (dr.CONNECTION_NETWORK_MAC, dr.format_mac(wifi_mac))
    for config_entry in hass.config_entries.async_entries(TPLINK_DOMAIN):
        entry = registry.async_get_device_by_connection(connection, config_entry.entry_id)
        if entry is not None:
            return entry
    return None


def _add_bluetooth_connection(
    registry: dr.DeviceRegistry, entry: dr.DeviceEntry, address: str
) -> None:
    """Store the address; the registry wants the full set of connections."""
    registry.async_update_device(
        entry.id, new_connections={*entry.connections, (dr.CONNECTION_BLUETOOTH, address)}
    )

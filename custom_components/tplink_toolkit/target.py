"""Resolve the device a service call targets."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from kasa.smart import SmartDevice
from kasa.smartcam import SmartCamDevice

from .const import DOMAIN, TPLINK_DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_BLE_ADDRESS = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def normalize_ble_address(value: str) -> str:
    """Return a Bluetooth address in the canonical upper-case form.

    An empty value stays empty and means no address was given.
    """
    address = value.strip().upper().replace("-", ":")
    if not address:
        return ""
    if not _BLE_ADDRESS.match(address):
        msg = f"invalid Bluetooth address: {value}"
        raise ValueError(msg)
    return address


@dataclass(frozen=True, slots=True)
class TplinkTarget:
    """A device of the TP-Link integration."""

    device: SmartDevice
    #: Children (strip sockets, hub sensors) are reached through their parent.
    is_child: bool
    registry_device_id: str
    entry: ConfigEntry


def _error(*, key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def resolve_tplink_device(hass: HomeAssistant, device_id: str) -> TplinkTarget:
    """Return the python-kasa device behind a registry device.

    The registry device carries the python-kasa device ID as identifier; it is
    matched against the parent and its children, so a child is never mistaken
    for its parent.
    """
    entry_device = dr.async_get(hass).async_get(device_id)
    if entry_device is None:
        raise _error(key="unknown_device")
    kasa_ids = {value for domain, value in entry_device.identifiers if domain == TPLINK_DOMAIN}
    entry = hass.config_entries.async_get_entry(entry_device.config_entry_id)
    if not kasa_ids or entry is None or entry.domain != TPLINK_DOMAIN:
        raise _error(key="not_tplink")
    if entry.state is not ConfigEntryState.LOADED:
        raise _error(key="not_loaded")
    parent = entry.runtime_data.parent_coordinator.device
    if isinstance(parent, SmartCamDevice) or not isinstance(parent, SmartDevice):
        raise _error(key="not_smart")
    if parent.device_id in kasa_ids:
        return TplinkTarget(parent, is_child=False, registry_device_id=device_id, entry=entry)
    for child in parent.children:
        if child.device_id in kasa_ids and isinstance(child, SmartDevice):
            return TplinkTarget(child, is_child=True, registry_device_id=device_id, entry=entry)
    raise _error(key="unknown_device")

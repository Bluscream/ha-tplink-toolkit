"""TP-Link Toolkit: Bluetooth Wi-Fi setup and power-user services for Tapo devices.

Device setup is a config flow that never creates entries; once a device is on
Wi-Fi it is handed to the TP-Link integration. The services are registered
here and become available once the single "TP-Link Toolkit" entry exists.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import homeassistant.helpers.config_validation as cv
from homeassistant.const import Platform
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .services import async_register_services

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:  # noqa: ARG001 - HA signature
    """Register the toolkit's services."""
    async_register_services(hass)
    return True


PLATFORMS: Final = [Platform.BUTTON, Platform.SELECT]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Add the toolkit's entities to TP-Link devices; services live in async_setup."""
    # Version 0.4.0 attached entities through device info, which created a
    # copy of every TP-Link device owned by this entry; they are now linked
    # to TP-Link's own devices, so the copies go.
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        registry.async_remove_device(device.id)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove the toolkit's entities."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

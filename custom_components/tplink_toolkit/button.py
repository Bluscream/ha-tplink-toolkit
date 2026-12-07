"""Buttons: restart over Bluetooth, and factory reset."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity
from homeassistant.components.button.const import ButtonDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .entity import ToolkitEntity, async_setup_device_entities, find_tplink_device
from .reboot import async_factory_reset, async_reboot_bluetooth

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

#: Seconds before the device restarts, so the reply gets out first.
REBOOT_DELAY = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the buttons to every TP-Link device."""

    def _buttons(device: dr.DeviceEntry) -> list[ButtonEntity]:
        return [RebootButton(device), FactoryResetButton(device)]

    async_setup_device_entities(hass, entry, async_add_entities, _buttons)


class RebootButton(ToolkitEntity, ButtonEntity):
    """Restart over Bluetooth, next to the TP-Link integration's Wi-Fi restart.

    It stays available while the TP-Link entry is loaded, also when the device
    is offline over Wi-Fi: that is when this route is needed.
    """

    _attr_device_class = ButtonDeviceClass.RESTART
    # Next to TP-Link's own Restart button.
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, device: dr.DeviceEntry) -> None:
        """Create the button for *device*."""
        super().__init__(device, "reboot_bluetooth")

    async def async_press(self) -> None:
        """Restart the device, also while its TP-Link entry is not loaded."""
        device = find_tplink_device(self.hass, self._kasa_id)
        entry = None
        if device is not None:
            entry = self.hass.config_entries.async_get_entry(device.config_entry_id)
        if device is None or entry is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="unknown_device")
        await async_reboot_bluetooth(self.hass, device, entry, REBOOT_DELAY)


class FactoryResetButton(ToolkitEntity, ButtonEntity):
    """Erase the device's settings over Wi-Fi; disabled until the user enables it."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, device: dr.DeviceEntry) -> None:
        """Create the button for *device*."""
        super().__init__(device, "factory_reset")

    async def async_press(self) -> None:
        """Reset the device; it can be set up again over Bluetooth."""
        await async_factory_reset(self._target().device)

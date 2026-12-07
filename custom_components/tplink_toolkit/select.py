"""Select what a light does when its power returns."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory, Platform
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from kasa.exceptions import KasaException

from .const import DOMAIN, TPLINK_DOMAIN
from .entity import ToolkitEntity, async_setup_device_entities

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

#: Only reads state the TP-Link integration already fetched; no device I/O.
SCAN_INTERVAL = timedelta(seconds=30)

OPTION_LAST_STATE = "last_states"
#: Store the light's current brightness and color as its power-on state.
OPTION_CURRENT = "custom"
_STATE_KEYS = ("brightness", "color_temp", "hue", "saturation")


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the select to TP-Link devices that have a light."""
    entities = er.async_get(hass)

    def _selects(device: dr.DeviceEntry) -> list[SelectEntity]:
        has_light = any(
            e.platform == TPLINK_DOMAIN and e.domain == Platform.LIGHT
            for e in er.async_entries_for_device(entities, device.id)
        )
        return [PowerOnSelect(device)] if has_light else []

    async_setup_device_entities(hass, entry, async_add_entities, _selects)


def _default_states(sys_info: dict[str, Any]) -> dict[str, Any] | None:
    states = sys_info.get("default_states")
    if not isinstance(states, dict) or states.get("type") not in (
        OPTION_LAST_STATE,
        OPTION_CURRENT,
    ):
        return None
    return states


class PowerOnSelect(ToolkitEntity, SelectEntity):
    """Restore the last state, or always start with the state chosen now."""

    _attr_should_poll = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, device: dr.DeviceEntry) -> None:
        """Create the select for *device*."""
        super().__init__(device, "power_on_state")
        self._attr_options = [OPTION_LAST_STATE, OPTION_CURRENT]

    async def async_update(self) -> None:
        """Read the mode from the TP-Link integration's last update."""
        target = self._try_target()
        states = _default_states(target.device.sys_info) if target else None
        self._attr_available = states is not None
        self._attr_current_option = states["type"] if states else None

    async def async_select_option(self, option: str) -> None:
        """Store the mode; the custom state is the light's current state."""
        target = self._target()
        default_states: dict[str, Any] = {"type": option}
        if option == OPTION_CURRENT:
            info = target.device.sys_info
            # The device rejects a custom state without all four values (-1001).
            default_states["state"] = {key: info.get(key, 0) for key in _STATE_KEYS}
        try:
            await target.device.protocol.query(
                {"set_device_info": {"default_states": default_states}}
            )
        except KasaException as ex:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_error",
                translation_placeholders={"error": str(ex)},
            ) from ex
        # Keep the TP-Link integration's copy current until its next update
        # reads the device again; otherwise the next poll shows the old mode.
        target.device.sys_info["default_states"] = default_states
        self._attr_current_option = option
        self.async_write_ha_state()

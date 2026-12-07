"""Tests for the buttons and the select added to TP-Link devices."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from kasa.exceptions import DeviceError, _ConnectionError
from kasa.smart import SmartDevice
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tplink_toolkit.const import DOMAIN

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.core import HomeAssistant

LIGHT_INFO: dict[str, Any] = {
    "brightness": 40,
    "color_temp": 3000,
    "hue": 0,
    "saturation": 0,
    "default_states": {"type": "last_states", "state": {}},
}


class Device:
    """A TP-Link main device, with a light entity when *light* is set."""

    def __init__(self, hass: HomeAssistant, kasa_id: str, *, light: bool) -> None:
        """Register it as core's tplink would."""
        self.device = MagicMock(spec=SmartDevice)
        self.device.device_id = kasa_id
        self.device.children = []
        self.device.alias = kasa_id
        self.device.mac = "00:11:22:33:44:55"
        self.device.model = "L430C"
        self.device.reboot = AsyncMock()
        self.device.protocol = MagicMock()
        self.device.protocol.query = AsyncMock(return_value={})
        self.device.protocol.close = AsyncMock()
        self.device.sys_info = dict(LIGHT_INFO) if light else {}
        self.entry = MockConfigEntry(domain="tplink", state=ConfigEntryState.LOADED)
        self.entry.add_to_hass(hass)
        self.entry.runtime_data = SimpleNamespace(
            parent_coordinator=SimpleNamespace(device=self.device)
        )
        self.registry_id = (
            dr.async_get(hass)
            .async_get_or_create(
                config_entry_id=self.entry.entry_id,
                identifiers={("tplink", kasa_id)},
                name=f"{kasa_id} lamp",
            )
            .id
        )
        if light:
            self.add_light(hass)

    def add_light(self, hass: HomeAssistant) -> None:
        """Register the light entity, as TP-Link does after the device."""
        self.device.sys_info = dict(LIGHT_INFO)
        er.async_get(hass).async_get_or_create(
            "light",
            "tplink",
            self.device.device_id,
            config_entry=self.entry,
            device_id=self.registry_id,
        )


async def _setup(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id="services").add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()


def _entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id is not None, unique_id
    return entity_id


async def test_entities_per_device(hass: HomeAssistant) -> None:
    """Every main device gets the buttons; only lights get the select."""
    Device(hass, "bulb", light=True)
    Device(hass, "plug", light=False)
    await _setup(hass)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("button", DOMAIN, "bulb_reboot_bluetooth")
    assert registry.async_get_entity_id("button", DOMAIN, "plug_reboot_bluetooth")
    assert registry.async_get_entity_id("select", DOMAIN, "bulb_power_on_state")
    assert registry.async_get_entity_id("select", DOMAIN, "plug_power_on_state") is None
    reset = registry.async_get(_entity_id(hass, "button", "bulb_factory_reset"))
    assert reset is not None
    assert reset.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_device_added_later(hass: HomeAssistant) -> None:
    """A device the TP-Link integration adds after startup gets its buttons."""
    await _setup(hass)
    Device(hass, "late", light=False)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get_entity_id("button", DOMAIN, "late_reboot_bluetooth")


async def test_reboot_button_uses_bluetooth_only(hass: HomeAssistant) -> None:
    """The button restarts over Bluetooth without trying Wi-Fi."""
    bulb = Device(hass, "bulb", light=True)
    registry = dr.async_get(hass)
    registry.async_update_device(
        bulb.registry_id, new_connections={(dr.CONNECTION_BLUETOOTH, "02:00:00:00:20:D5")}
    )
    await _setup(hass)
    session = MagicMock()
    session.reboot = AsyncMock()
    opened: list[str] = []

    @asynccontextmanager
    async def _setup_session(
        _hass: HomeAssistant, address: str, *, auth_hash: bytes | None = None
    ) -> AsyncIterator[MagicMock]:
        del auth_hash
        opened.append(address)
        yield session

    entity_id = _entity_id(hass, "button", "bulb_reboot_bluetooth")
    with patch("custom_components.tplink_toolkit.reboot.setup_session", _setup_session):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: entity_id}, blocking=True
        )
    assert opened == ["02:00:00:00:20:D5"]
    session.reboot.assert_awaited_once_with(1)
    bulb.device.reboot.assert_not_awaited()


async def test_reboot_button_without_bluetooth(hass: HomeAssistant) -> None:
    """A device no adapter has seen reports that instead of failing silently."""
    Device(hass, "bulb", light=True)
    await _setup(hass)
    with pytest.raises(HomeAssistantError, match="No Bluetooth adapter"):
        await hass.services.async_call(
            "button",
            "press",
            {ATTR_ENTITY_ID: _entity_id(hass, "button", "bulb_reboot_bluetooth")},
            blocking=True,
        )


async def test_factory_reset_button(hass: HomeAssistant) -> None:
    """Once enabled, the button sends device_reset once; a device error is reported.

    A device that erases itself may not answer, so a lost connection counts as
    success.
    """
    bulb = Device(hass, "bulb", light=True)
    await _setup(hass)
    entity_id = _entity_id(hass, "button", "bulb_factory_reset")
    er.async_get(hass).async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(hass.config_entries.async_entries(DOMAIN)[0].entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: entity_id}, blocking=True)
    bulb.device.protocol.query.assert_awaited_once_with({"device_reset": None}, retry_count=0)

    bulb.device.protocol.query.side_effect = _ConnectionError("gone")
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: entity_id}, blocking=True)

    bulb.device.protocol.query.side_effect = DeviceError("refused")
    with pytest.raises(HomeAssistantError, match="refused"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: entity_id}, blocking=True
        )


async def test_power_on_select(hass: HomeAssistant) -> None:
    """The select shows the mode and stores the light's full current state."""
    bulb = Device(hass, "bulb", light=True)
    await _setup(hass)
    entity_id = _entity_id(hass, "select", "bulb_power_on_state")
    assert hass.states.get(entity_id).state == "last_states"

    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: entity_id, "option": "custom"}, blocking=True
    )
    bulb.device.protocol.query.assert_awaited_once_with(
        {
            "set_device_info": {
                "default_states": {
                    "type": "custom",
                    "state": {"brightness": 40, "color_temp": 3000, "hue": 0, "saturation": 0},
                }
            }
        }
    )
    assert hass.states.get(entity_id).state == "custom"


async def test_select_unavailable_without_tplink(hass: HomeAssistant) -> None:
    """With the TP-Link entry not loaded, the select is unavailable."""
    bulb = Device(hass, "bulb", light=True)
    bulb.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    await _setup(hass)
    entity_id = _entity_id(hass, "select", "bulb_power_on_state")
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE


async def test_entity_ids_name_the_device(hass: HomeAssistant) -> None:
    """Regression: entities were named after the toolkit entry, not the device."""
    Device(hass, "bulb", light=True)
    Device(hass, "plug", light=False)
    await _setup(hass)
    assert (
        _entity_id(hass, "button", "bulb_reboot_bluetooth") == "button.bulb_lamp_restart_bluetooth"
    )
    assert (
        _entity_id(hass, "button", "plug_reboot_bluetooth") == "button.plug_lamp_restart_bluetooth"
    )
    assert _entity_id(hass, "select", "bulb_power_on_state") == "select.bulb_lamp_power_on_state"


async def test_light_added_after_startup_gets_the_select(hass: HomeAssistant) -> None:
    """Regression: TP-Link creates the device before its light, so the select was skipped."""
    await _setup(hass)
    bulb = Device(hass, "late", light=False)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("select", DOMAIN, "late_power_on_state") is None
    bulb.add_light(hass)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("select", DOMAIN, "late_power_on_state")
    # The buttons were not added a second time.
    assert len([e for e in registry.entities.values() if e.platform == DOMAIN]) == 3


async def test_device_re_added_keeps_working(hass: HomeAssistant) -> None:
    """Regression: a device removed and added back left dead entities behind."""
    first = Device(hass, "bulb", light=True)
    await _setup(hass)
    entity_id = _entity_id(hass, "button", "bulb_factory_reset")
    er.async_get(hass).async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(hass.config_entries.async_entries(DOMAIN)[0].entry_id)
    await hass.async_block_till_done()

    dr.async_get(hass).async_remove_device(first.registry_id)
    second = Device(hass, "bulb", light=True)
    await hass.async_block_till_done()

    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: entity_id}, blocking=True)
    first.device.protocol.query.assert_not_awaited()
    second.device.protocol.query.assert_awaited_once()


async def test_entities_sit_on_the_tplink_device(hass: HomeAssistant) -> None:
    """Regression: device info created a second device owned by the toolkit entry."""
    bulb = Device(hass, "bulb", light=True)
    await _setup(hass)
    entity = er.async_get(hass).async_get(_entity_id(hass, "button", "bulb_reboot_bluetooth"))
    assert entity is not None
    assert entity.device_id == bulb.registry_id
    toolkit_entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert dr.async_entries_for_config_entry(dr.async_get(hass), toolkit_entry.entry_id) == []

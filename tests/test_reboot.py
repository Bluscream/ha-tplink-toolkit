"""Tests for restarting over Wi-Fi with a Bluetooth fallback."""

from __future__ import annotations

import base64
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import probatio
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from kasa.exceptions import KasaException, _ConnectionError
from kasa.smart import SmartDevice
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tplink_toolkit import ble_link
from custom_components.tplink_toolkit.const import DOMAIN
from custom_components.tplink_toolkit.kasa_ble import SERVICE_UUID

from .conftest import inject_service_info, make_service_info

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator

    from homeassistant.core import HomeAssistant

WIFI_MAC = "02:00:00:00:20:D3"
BLE_ADDRESS = "02:00:00:00:20:D5"
SECRET = bytes(range(32))
BOUND = bytes.fromhex("01020200fedcba9876543210010180")


class Bulb:
    """A bound bulb in the TP-Link integration."""

    def __init__(self, hass: HomeAssistant, *, credentials_hash: str | None) -> None:
        """Register it as core's tplink would."""
        self.device = MagicMock(spec=SmartDevice)
        self.device.device_id = "bulb-id"
        self.device.children = []
        self.device.mac = WIFI_MAC
        self.device.model = "L430C"
        self.device.alias = "Kitchen"
        self.device.reboot = AsyncMock()
        data = {"credentials_hash": credentials_hash} if credentials_hash else {}
        entry = MockConfigEntry(domain="tplink", state=ConfigEntryState.LOADED, data=data)
        entry.add_to_hass(hass)
        entry.runtime_data = SimpleNamespace(parent_coordinator=SimpleNamespace(device=self.device))
        self.registry_id = (
            dr.async_get(hass)
            .async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={("tplink", "bulb-id")},
                connections={(dr.CONNECTION_NETWORK_MAC, WIFI_MAC.lower())},
            )
            .id
        )


@pytest.fixture
async def toolkit(hass: HomeAssistant) -> None:
    """Set up the toolkit with its services entry."""
    MockConfigEntry(domain=DOMAIN, unique_id="services").add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()


@pytest.fixture
def ble() -> Generator[dict[str, Any]]:
    """Patch the Bluetooth session and record how it was opened."""
    record: dict[str, Any] = {"session": MagicMock()}
    record["session"].reboot = AsyncMock()

    @asynccontextmanager
    async def _setup(
        _hass: HomeAssistant, address: str, *, auth_hash: bytes | None = None
    ) -> AsyncIterator[MagicMock]:
        record["address"] = address
        record["auth_hash"] = auth_hash
        yield record["session"]

    # Only undo these patches; patch.stopall() would also stop the harness's.
    with ExitStack() as stack:
        for module in ("reboot", "services"):
            stack.enter_context(
                patch(f"custom_components.tplink_toolkit.{module}.setup_session", _setup)
            )
        yield record


async def _reboot(hass: HomeAssistant, data: dict[str, Any]) -> Any:
    return await hass.services.async_call(
        DOMAIN, "reboot", {"delay": 2, **data}, blocking=True, return_response=True
    )


@pytest.mark.usefixtures("toolkit")
async def test_wifi_first(hass: HomeAssistant, ble: dict[str, Any]) -> None:
    """A reachable device restarts over Wi-Fi without touching Bluetooth."""
    bulb = Bulb(hass, credentials_hash=None)
    assert await _reboot(hass, {"device_id": bulb.registry_id}) == {"route": "wifi"}
    bulb.device.reboot.assert_awaited_once_with(2)
    assert "address" not in ble


@pytest.mark.usefixtures("toolkit")
async def test_falls_back_to_bluetooth_and_remembers(
    hass: HomeAssistant, ble: dict[str, Any]
) -> None:
    """Without Wi-Fi the device is found by its advertisement and restarted."""
    bulb = Bulb(hass, credentials_hash=base64.b64encode(SECRET).decode())
    bulb.device.reboot.side_effect = _ConnectionError("no route to host")
    inject_service_info(hass, make_service_info("L430C_20D3", BLE_ADDRESS, {SERVICE_UUID: BOUND}))
    await hass.async_block_till_done()

    assert await _reboot(hass, {"device_id": bulb.registry_id}) == {"route": "bluetooth"}
    assert ble["address"] == BLE_ADDRESS
    # A bound device logs in with the hash its TP-Link entry stores.
    assert ble["auth_hash"] == SECRET
    ble["session"].reboot.assert_awaited_once_with(2)
    device = dr.async_get(hass).async_get(bulb.registry_id)
    assert isinstance(device, dr.DeviceEntry)
    assert (dr.CONNECTION_BLUETOOTH, BLE_ADDRESS) in device.connections


@pytest.mark.usefixtures("toolkit")
async def test_unbound_device_uses_the_setup_login(
    hass: HomeAssistant, ble: dict[str, Any]
) -> None:
    """Regression: a device set up without the Tapo app got the account login and hung."""
    bulb = Bulb(hass, credentials_hash=base64.b64encode(SECRET).decode())
    bulb.device.reboot.side_effect = _ConnectionError("no route to host")
    unbound = bytes.fromhex("010102000123456789abcdef010180")
    inject_service_info(hass, make_service_info("L430C_20D3", BLE_ADDRESS, {SERVICE_UUID: unbound}))
    await hass.async_block_till_done()

    assert await _reboot(hass, {"device_id": bulb.registry_id}) == {"route": "bluetooth"}
    assert ble["auth_hash"] is None


@pytest.mark.usefixtures("toolkit")
async def test_no_bluetooth_address(hass: HomeAssistant, ble: dict[str, Any]) -> None:
    """With Wi-Fi down and no advertisement seen, the Wi-Fi error is reported."""
    bulb = Bulb(hass, credentials_hash=None)
    bulb.device.reboot.side_effect = _ConnectionError("no route to host")
    with pytest.raises(HomeAssistantError, match="no route to host"):
        await _reboot(hass, {"device_id": bulb.registry_id})
    assert "address" not in ble


@pytest.mark.usefixtures("toolkit")
async def test_both_routes_fail(hass: HomeAssistant, ble: dict[str, Any]) -> None:
    """Both errors are reported when Bluetooth fails too."""
    bulb = Bulb(hass, credentials_hash=None)
    bulb.device.reboot.side_effect = _ConnectionError("wifi down")
    registry = dr.async_get(hass)
    device = registry.async_get(bulb.registry_id)
    assert isinstance(device, dr.DeviceEntry)
    registry.async_update_device(
        bulb.registry_id,
        new_connections={*device.connections, (dr.CONNECTION_BLUETOOTH, BLE_ADDRESS)},
    )
    ble["session"].reboot.side_effect = KasaException("login failed")
    with pytest.raises(HomeAssistantError, match=r"wifi down.*login failed"):
        await _reboot(hass, {"device_id": bulb.registry_id})
    # The stored connection was used without a scan.
    assert ble["address"] == BLE_ADDRESS


@pytest.mark.usefixtures("toolkit")
async def test_reboot_by_ble_address(hass: HomeAssistant, ble: dict[str, Any]) -> None:
    """A device waiting for setup restarts by its Bluetooth address."""
    assert await _reboot(hass, {"ble_address": BLE_ADDRESS.lower()}) == {"route": "bluetooth"}
    assert ble["address"] == BLE_ADDRESS
    assert ble["auth_hash"] is None


@pytest.mark.usefixtures("toolkit")
async def test_reboot_needs_a_delay(hass: HomeAssistant) -> None:
    """With delay 0 the device does not answer, which would look like a failure."""
    with pytest.raises(probatio.Invalid):
        await _reboot(hass, {"ble_address": BLE_ADDRESS, "delay": 0})


async def test_offset_mac() -> None:
    """The Bluetooth address is the Wi-Fi MAC plus two, with carry."""
    assert ble_link._offset_mac(WIFI_MAC, 2) == BLE_ADDRESS
    assert ble_link._offset_mac("02-00-00-00-10-43", 2) == "02:00:00:00:10:45"
    assert ble_link._offset_mac("00:00:00:00:00:FF", 2) == "00:00:00:00:01:01"
    assert ble_link._offset_mac("nonsense", 2) is None


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (base64.b64encode(SECRET).decode(), SECRET),
        (None, None),
        ("%%%", None),
        (base64.b64encode(b"short").decode(), None),
    ],
    ids=["valid", "missing", "garbage", "wrong-length"],
)
async def test_auth_hash_for(stored: str | None, expected: bytes | None) -> None:
    """Only a well-formed 32-byte hash is used."""
    entry = MockConfigEntry(domain="tplink", data={"credentials_hash": stored} if stored else {})
    assert ble_link.auth_hash_for(entry) == expected


async def test_remember_after_setup(hass: HomeAssistant) -> None:
    """The setup flow stores the Bluetooth address on the new device."""
    entry = MockConfigEntry(domain="tplink")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, "02:00:00:00:10:43")},
    )
    ble_link.remember_ble_address(hass, "02-00-00-00-10-43", "02:00:00:00:10:45")
    updated = dr.async_get(hass).async_get(device.id)
    assert isinstance(updated, dr.DeviceEntry)
    assert (dr.CONNECTION_BLUETOOTH, "02:00:00:00:10:45") in updated.connections

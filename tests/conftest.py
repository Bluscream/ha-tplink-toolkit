"""Fixtures for TP-Link Toolkit tests."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_get_advertisement_callback,
)
from homeassistant.setup import async_setup_component
from kasa.device import WifiNetwork

from custom_components.tplink_toolkit.provisioning import Handover, HandoverResult

if TYPE_CHECKING:
    import asyncio
    from collections.abc import AsyncIterator, Generator

    from homeassistant.core import HomeAssistant


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load the integration from custom_components."""


@pytest.fixture(autouse=True)
async def bluetooth(
    hass: HomeAssistant,
    mock_bluetooth: None,  # noqa: ARG001 - requested for its patches; marks do not apply to fixtures
) -> None:
    """Set up Bluetooth with the scanner and adapters mocked out."""
    assert await async_setup_component(hass, "bluetooth", {})
    await hass.async_block_till_done()


def make_service_info(
    name: str, address: str, service_data: dict[str, bytes]
) -> BluetoothServiceInfoBleak:
    """Build a connectable advertisement as Home Assistant's scanner would."""
    return BluetoothServiceInfoBleak(
        name=name,
        address=address,
        rssi=-60,
        manufacturer_data={},
        service_data=service_data,
        service_uuids=[],
        source="local",
        device=BLEDevice(address, name, None),
        advertisement=AdvertisementData(
            local_name=name,
            manufacturer_data={},
            service_data=service_data,
            service_uuids=[],
            tx_power=None,
            rssi=-60,
            platform_data=(),
        ),
        connectable=True,
        time=monotonic_time_coarse(),
        tx_power=None,
    )


def inject_service_info(hass: HomeAssistant, info: BluetoothServiceInfoBleak) -> None:
    """Feed an advertisement into Home Assistant's Bluetooth manager."""
    async_get_advertisement_callback(hass)(info)


@dataclass
class FakeSession:
    """Stands in for a logged-in BleSetupSession."""

    # Tapo devices report key types as names; released python-kasa types the
    # field as int (fixed in the BLE onboarding branch).
    networks: list[WifiNetwork] = field(
        default_factory=lambda: [
            WifiNetwork(ssid="HomeWiFi", key_type="wpa2_psk", signal_level=1),  # type: ignore[arg-type]
            WifiNetwork(ssid="HomeWiFi", key_type="wpa2_psk", signal_level=2),  # type: ignore[arg-type]
            WifiNetwork(ssid="Guest", key_type="none", signal_level=1),  # type: ignore[arg-type]
        ]
    )
    joined: list[tuple[str, str, str]] = field(default_factory=list)
    #: Raised when connecting, before any request.
    connect_error: BaseException | None = None
    scan_error: BaseException | None = None
    #: Raised while waiting for the device to join, after the credentials were sent.
    join_error: BaseException | None = None
    device_info: dict[str, Any] = field(default_factory=lambda: {"ip": "192.0.2.8"})
    #: Set to block wait_for_wifi until released.
    release: asyncio.Event | None = None

    async def wifi_scan(self) -> list[WifiNetwork]:
        """Return the configured networks, or raise the configured error."""
        if self.scan_error:
            raise self.scan_error
        return self.networks

    async def wifi_join(self, ssid: str, password: str, keytype: str) -> None:
        """Record the credentials."""
        self.joined.append((ssid, password, keytype))

    async def wait_for_wifi(self, timeout: float = 60.0) -> dict[str, Any]:  # noqa: ARG002, ASYNC109 - mirrors BleSetupSession.wait_for_wifi
        """Connect, or raise the configured error."""
        if self.release is not None:
            await self.release.wait()
        if self.join_error:
            raise self.join_error
        return {"status": "connected"}

    async def get_device_info(self) -> dict[str, Any]:
        """Return the configured device info."""
        return self.device_info


@pytest.fixture
def fake_session() -> Generator[FakeSession]:
    """Patch the Bluetooth session used by the flow."""
    session = FakeSession()

    @asynccontextmanager
    async def _setup_session(_hass: HomeAssistant, _address: str) -> AsyncIterator[FakeSession]:
        if session.connect_error:
            raise session.connect_error
        yield session

    with patch("custom_components.tplink_toolkit.config_flow.setup_session", _setup_session):
        yield session


@pytest.fixture
def add_to_tplink() -> Generator[AsyncMock]:
    """Patch the handover to the TP-Link integration."""
    with patch(
        "custom_components.tplink_toolkit.config_flow.async_add_to_tplink",
        AsyncMock(return_value=HandoverResult(Handover.ADDED)),
    ) as mock:
        yield mock

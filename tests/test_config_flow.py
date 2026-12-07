"""Tests for the TP-Link Toolkit config flow."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    SOURCE_IGNORE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from kasa.exceptions import KasaException
from kasa.exceptions import TimeoutError as KasaTimeoutError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tplink_toolkit.const import DOMAIN
from custom_components.tplink_toolkit.kasa_ble import SERVICE_UUID, WifiJoinTimeoutError
from custom_components.tplink_toolkit.provisioning import (
    DeviceNotReachableError,
    Handover,
    HandoverResult,
)

from .conftest import FakeSession, inject_service_info, make_service_info

if TYPE_CHECKING:
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
    from homeassistant.core import HomeAssistant

ADDRESS = "02:00:00:00:10:45"
UNCONFIGURED = bytes.fromhex("010902000123456789abcdef010180")
ON_WIFI = bytes.fromhex("010102000123456789abcdef010180")
BOUND = bytes.fromhex("010b02000123456789abcdef010180")
TPAP = bytes.fromhex("040902000123456789abcdef010180")
PLUG = bytes.fromhex("010903000123456789abcdef010180")


def _service_info(data: bytes, address: str = ADDRESS) -> BluetoothServiceInfoBleak:
    return make_service_info("L430C_1043", address, {SERVICE_UUID: data})


async def _settle(hass: HomeAssistant, result: ConfigFlowResult) -> ConfigFlowResult:
    """Follow progress screens until the flow shows something else."""
    while result["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


async def _configure(
    hass: HomeAssistant, flow_id: str, user_input: dict[str, Any] | None = None
) -> ConfigFlowResult:
    return await _settle(hass, await hass.config_entries.flow.async_configure(flow_id, user_input))


async def _start_bluetooth(hass: HomeAssistant, data: bytes = UNCONFIGURED) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=_service_info(data)
    )


async def _start_device_setup(hass: HomeAssistant) -> ConfigFlowResult:
    """Open the user flow and pick device setup from its menu."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "device"}
    )


async def _to_wifi_form(hass: HomeAssistant) -> ConfigFlowResult:
    result = await _start_bluetooth(hass)
    assert result["step_id"] == "bluetooth_confirm"
    result = await _configure(hass, result["flow_id"], {})
    assert result["step_id"] == "wifi"
    return result


async def test_bluetooth_happy_path(
    hass: HomeAssistant, fake_session: FakeSession, add_to_tplink: AsyncMock
) -> None:
    """A discovered bulb is put on Wi-Fi and handed to TP-Link."""
    result = await _to_wifi_form(hass)
    assert result["data_schema"] is not None
    assert result["data_schema"].schema["ssid"].config["options"] == ["HomeWiFi", "Guest"]

    with patch(
        "custom_components.tplink_toolkit.config_flow.async_rediscover_address"
    ) as rediscover:
        result = await _configure(
            hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "secret"}
        )
    # Other integrations, e.g. TP-Link Bluetooth, are offered the device again.
    rediscover.assert_called_once_with(hass, "02:00:00:00:10:45")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "added"
    assert result["description_placeholders"] == {
        "name": "L430C_1043",
        "ssid": "HomeWiFi",
        "host": "192.0.2.8",
    }
    assert fake_session.joined == [("HomeWiFi", "secret", "wpa2_psk")]
    add_to_tplink.assert_awaited_once_with(hass, "192.0.2.8")


async def test_progress_screens(
    hass: HomeAssistant, fake_session: FakeSession, add_to_tplink: AsyncMock
) -> None:
    """A join that takes a while shows the progress screen."""
    fake_session.release = asyncio.Event()
    result = await _to_wifi_form(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"ssid": "HomeWiFi", "password": "secret"}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "join"
    fake_session.release.set()
    result = await _settle(hass, result)
    assert result["reason"] == "added"
    add_to_tplink.assert_awaited_once()


async def test_open_network(
    hass: HomeAssistant, fake_session: FakeSession, add_to_tplink: AsyncMock
) -> None:
    """An empty password joins an open network."""
    result = await _to_wifi_form(hass)
    await _configure(hass, result["flow_id"], {"ssid": "Guest"})
    assert fake_session.joined == [("Guest", "", "none")]
    add_to_tplink.assert_awaited_once()


@pytest.mark.usefixtures("add_to_tplink")
async def test_secured_network_needs_password(
    hass: HomeAssistant, fake_session: FakeSession
) -> None:
    """An empty password for a secured network is rejected before joining."""
    result = await _to_wifi_form(hass)
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi"})
    assert result["step_id"] == "wifi"
    assert result["errors"] == {"password": "password_required"}
    assert fake_session.joined == []


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        (("join", WifiJoinTimeoutError("did not connect")), "join_failed"),
        (("join", KasaTimeoutError("no reply")), "join_unverified"),
        (("join", KasaException("lost")), "join_unverified"),
        (("connect", DeviceNotReachableError("gone")), "not_reachable"),
        (("connect", KasaException("login failed")), "cannot_connect"),
        (("join", RuntimeError("boom")), "unknown"),
    ],
    ids=["no-join", "bt-timeout", "bt-lost", "unreachable", "connect", "unexpected"],
)
async def test_join_errors_return_to_wifi_form(
    hass: HomeAssistant,
    fake_session: FakeSession,
    add_to_tplink: AsyncMock,
    case: tuple[str, Exception],
    expected: str,
) -> None:
    """A failed join shows the error, keeps the network and lets the user retry.

    Regressions: an unexpected error left the progress screen spinning, and a
    Bluetooth timeout after the credentials were sent was reported as a wrong
    password.
    """
    stage, error = case
    result = await _to_wifi_form(hass)
    if stage == "connect":
        fake_session.connect_error = error
    else:
        fake_session.join_error = error
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "x"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "wifi"
    assert result["errors"] == {"base": expected}
    assert result["data_schema"] is not None
    ssid_key = next(key for key in result["data_schema"].schema if key == "ssid")
    assert ssid_key.description == {"suggested_value": "HomeWiFi"}

    fake_session.join_error = None
    fake_session.connect_error = None
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "right"})
    assert result["reason"] == "added"
    add_to_tplink.assert_awaited_once()


@pytest.mark.usefixtures("add_to_tplink")
async def test_lost_link_after_connecting_is_unverified(
    hass: HomeAssistant, fake_session: FakeSession
) -> None:
    """The device may drop Bluetooth right after it joined Wi-Fi."""
    result = await _to_wifi_form(hass)

    async def _timeout() -> dict[str, Any]:
        msg = "Timed out waiting for get_device_info"
        raise KasaTimeoutError(msg)

    fake_session.get_device_info = _timeout  # type: ignore[method-assign]
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "x"})
    assert result["errors"] == {"base": "join_unverified"}


@pytest.mark.usefixtures("add_to_tplink")
@pytest.mark.parametrize("info", [{}, {"ip": "0.0.0.0"}, {"ip": 5}], ids=["none", "unset", "type"])  # noqa: S104 - an address the device reports
async def test_missing_address_is_an_error(
    hass: HomeAssistant, fake_session: FakeSession, info: dict[str, Any]
) -> None:
    """Regression: a reply without a usable address crashed or was accepted."""
    fake_session.device_info = info
    result = await _to_wifi_form(hass)
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "x"})
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(("known", "reason"), [(True, "already_in_tplink"), (False, "on_wifi")])
async def test_already_configured_checks_the_mac(
    hass: HomeAssistant,
    add_to_tplink: AsyncMock,
    fake_session: FakeSession,
    known: bool,  # noqa: FBT001 - parametrized
    reason: str,
) -> None:
    """Regression: TP-Link matching another device's old address counted as success."""
    fake_session.device_info["mac"] = "02-00-00-00-10-43"
    if known:
        entry = MockConfigEntry(domain="tplink")
        entry.add_to_hass(hass)
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            connections={(dr.CONNECTION_NETWORK_MAC, "02:00:00:00:10:43")},
        )
    add_to_tplink.return_value = HandoverResult(Handover.ALREADY_CONFIGURED)
    result = await _to_wifi_form(hass)
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "x"})
    assert result["reason"] == reason


@pytest.mark.usefixtures("fake_session")
@pytest.mark.parametrize(
    ("handover", "reason"),
    [
        (HandoverResult(Handover.ALREADY_CONFIGURED), "already_in_tplink"),
        (HandoverResult(Handover.FAILED), "on_wifi"),
    ],
)
async def test_handover_outcomes(
    hass: HomeAssistant, add_to_tplink: AsyncMock, handover: HandoverResult, reason: str
) -> None:
    """Each handover outcome ends with its own message and the address."""
    add_to_tplink.return_value = handover
    result = await _to_wifi_form(hass)
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "x"})
    assert result["reason"] == reason
    assert result["description_placeholders"] is not None
    assert result["description_placeholders"]["host"] == "192.0.2.8"


@pytest.mark.usefixtures("fake_session")
async def test_handover_needing_input_continues_in_tplink(
    hass: HomeAssistant, add_to_tplink: AsyncMock
) -> None:
    """When TP-Link asks for more, the user is sent to its flow."""
    # Home Assistant checks that the next flow exists; any open flow will do.
    inject_service_info(hass, _service_info(UNCONFIGURED, "AA:BB:CC:DD:EE:03"))
    await hass.async_block_till_done()
    other = await _start_device_setup(hass)
    add_to_tplink.return_value = HandoverResult(Handover.NEEDS_INPUT, other["flow_id"])
    result = await _to_wifi_form(hass)
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "x"})
    assert result["reason"] == "continue_in_tplink"
    assert result["next_flow"] == ("config_flow", other["flow_id"])


@pytest.mark.usefixtures("fake_session")
async def test_handover_exception_still_reports_address(
    hass: HomeAssistant, add_to_tplink: AsyncMock
) -> None:
    """Regression: a handover error lost the result of a successful join."""
    add_to_tplink.side_effect = RuntimeError("tplink broke")
    result = await _to_wifi_form(hass)
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "x"})
    assert result["reason"] == "on_wifi"
    assert result["description_placeholders"] is not None
    assert result["description_placeholders"]["host"] == "192.0.2.8"


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (BOUND, "already_bound"),
        (ON_WIFI, "already_on_wifi"),
        (TPAP, "not_supported"),
        (PLUG, "not_supported"),
    ],
    ids=["bound", "on_wifi", "tpap", "plug"],
)
async def test_bluetooth_ignored_devices(hass: HomeAssistant, data: bytes, reason: str) -> None:
    """Devices that do not need setup, or are not supported, are skipped."""
    result = await _start_bluetooth(hass, data)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


@pytest.mark.parametrize(
    ("online", "after_boot", "result_type"),
    [
        (True, UNCONFIGURED, "abort"),
        (False, ON_WIFI, "abort"),
        (False, UNCONFIGURED, "form"),
    ],
    ids=["online", "back-from-power-cut", "really-reset"],
)
async def test_booting_device_known_to_tplink(
    hass: HomeAssistant,
    online: bool,  # noqa: FBT001 - parametrized
    after_boot: bytes,
    result_type: str,
) -> None:
    """Regression: a set-up bulb restarting or powered back on showed a discovery card.

    While it boots, it advertises "needs setup". A bulb TP-Link knows and
    reaches is skipped. One TP-Link does not reach, e.g. after a power cut,
    gets time to boot and is offered only if it still needs setup.
    """
    entry = MockConfigEntry(domain="tplink", state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        parent_coordinator=SimpleNamespace(last_update_success=online)
    )
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, ADDRESS)},
    )

    module = "custom_components.tplink_toolkit.config_flow"
    with (
        patch(f"{module}.asyncio.sleep", AsyncMock()),
        patch(f"{module}.async_last_service_info", return_value=_service_info(after_boot)),
    ):
        result = await _start_bluetooth(hass)
    assert result["type"] == result_type


async def test_skipped_device_is_rediscovered_after_reset(hass: HomeAssistant) -> None:
    """Regression: a device first seen on Wi-Fi was never offered after a reset."""
    with patch(
        "custom_components.tplink_toolkit.config_flow.async_clear_address_from_match_history"
    ) as clear:
        result = await _start_bluetooth(hass, ON_WIFI)
    assert result["reason"] == "already_on_wifi"
    clear.assert_called_once_with(hass, ADDRESS)


@pytest.mark.usefixtures("fake_session")
async def test_confirm_rechecks_latest_advertisement(hass: HomeAssistant) -> None:
    """Regression: a paired bulb booting up was offered for setup."""
    result = await _start_bluetooth(hass)
    inject_service_info(hass, _service_info(BOUND))
    await hass.async_block_till_done()
    result = await _configure(hass, result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_bound"


async def test_scan_failure_offers_retry(hass: HomeAssistant, fake_session: FakeSession) -> None:
    """Regression: a failed scan aborted, and the card did not come back."""
    fake_session.scan_error = DeviceNotReachableError("no slot")
    result = await _start_bluetooth(hass)
    result = await _configure(hass, result["flow_id"], {})
    assert result["step_id"] == "retry_scan"
    assert result["errors"] == {"base": "not_reachable"}

    fake_session.scan_error = None
    result = await _configure(hass, result["flow_id"], {})
    assert result["step_id"] == "wifi"


@pytest.mark.usefixtures("fake_session", "add_to_tplink")
async def test_user_flow_lists_candidates_and_cleans_up(hass: HomeAssistant) -> None:
    """The user flow offers devices needing setup and ends their discovery card."""
    MockConfigEntry(domain=DOMAIN, unique_id="AA:BB:CC:DD:EE:02", source=SOURCE_IGNORE).add_to_hass(
        hass
    )
    for address, data in (
        (ADDRESS, UNCONFIGURED),
        ("AA:BB:CC:DD:EE:01", ON_WIFI),
        ("AA:BB:CC:DD:EE:02", UNCONFIGURED),
    ):
        inject_service_info(hass, _service_info(data, address))
    await hass.async_block_till_done()
    # The discovery card for the same device, as Bluetooth would create it.
    await _start_bluetooth(hass)
    discovery = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["unique_id"] for flow in discovery] == [ADDRESS]

    result = await _start_device_setup(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["data_schema"] is not None
    assert list(result["data_schema"].schema["address"].container) == [ADDRESS]

    result = await _configure(hass, result["flow_id"], {"address": ADDRESS})
    result = await _configure(hass, result["flow_id"], {"ssid": "HomeWiFi", "password": "x"})
    assert result["reason"] == "added"
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


@pytest.mark.usefixtures("fake_session")
async def test_user_flow_rechecks_selected_device(hass: HomeAssistant) -> None:
    """Regression: the user step skipped the re-check of the advertisement."""
    inject_service_info(hass, _service_info(UNCONFIGURED))
    await hass.async_block_till_done()
    result = await _start_device_setup(hass)
    inject_service_info(hass, _service_info(BOUND))
    await hass.async_block_till_done()
    result = await _configure(hass, result["flow_id"], {"address": ADDRESS})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_user_flow_without_devices(hass: HomeAssistant) -> None:
    """Nothing to set up aborts right away."""
    result = await _start_device_setup(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_closing_the_dialog_cancels_the_join(
    hass: HomeAssistant, fake_session: FakeSession
) -> None:
    """Aborting the flow during the join cancels it."""
    fake_session.release = asyncio.Event()
    result = await _to_wifi_form(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"ssid": "HomeWiFi", "password": "x"}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []

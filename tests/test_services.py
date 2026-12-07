"""Tests for the toolkit's actions."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from kasa.exceptions import DeviceError, SmartErrorCode, _ConnectionError
from kasa.smart import SmartDevice
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
    async_capture_events,
)

from custom_components.tplink_toolkit.const import DOMAIN
from custom_components.tplink_toolkit.provisioning import DeviceNotReachableError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator

    from homeassistant.core import HomeAssistant

BLE_ADDRESS = "AA:BB:CC:DD:EE:FF"


def _kasa_device(
    device_id: str, replies: dict[str, Any], calls: list[tuple[str, Any]]
) -> MagicMock:
    device = MagicMock(spec=SmartDevice)
    device.device_id = device_id
    device.children = []
    # protocol is set per instance, so the class spec does not include it.
    device.protocol = MagicMock()

    async def _query(request: dict[str, Any], retry_count: int = 3) -> dict[str, Any]:  # noqa: ARG001 - protocol signature
        ((method, params),) = request.items()
        calls.append((method, params))
        if method not in replies:
            msg = f"{method} is not supported"
            raise DeviceError(msg, error_code=SmartErrorCode.UNKNOWN_METHOD_ERROR)
        return {method: replies[method]}

    device.protocol.query = AsyncMock(side_effect=_query)
    device.wifi_join = AsyncMock()
    return device


class FakeTplink:
    """A loaded TP-Link entry with a parent device and one child."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Register the devices as core's tplink would."""
        self.replies: dict[str, Any] = {
            "get_device_info": {"model": "L430C", "mac": "00-00-00-00-00-01", "ssid": "TkVU"},
            "get_device_usage": {"time_usage": {"today": 5}},
            "device_reset": {},
            "device_reboot": {},
            "set_device_info": {},
        }
        self.calls: list[tuple[str, Any]] = []
        self.child_calls: list[tuple[str, Any]] = []
        self.device = _kasa_device("parent-id", self.replies, self.calls)
        self.child = _kasa_device("child-id", self.replies, self.child_calls)
        self.device.children = [self.child]
        entry = MockConfigEntry(domain="tplink", state=ConfigEntryState.LOADED)
        entry.add_to_hass(hass)
        entry.runtime_data = SimpleNamespace(parent_coordinator=SimpleNamespace(device=self.device))
        registry = dr.async_get(hass)
        self.device_id = registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("tplink", "parent-id")}
        ).id
        self.child_device_id = registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("tplink", "child-id")}
        ).id


@pytest.fixture
async def toolkit(hass: HomeAssistant) -> None:
    """Set up the toolkit with its services entry."""
    MockConfigEntry(domain=DOMAIN, unique_id="services").add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()


@pytest.fixture
def tplink(hass: HomeAssistant) -> FakeTplink:
    """Add a TP-Link entry with a parent and a child device."""
    return FakeTplink(hass)


@pytest.fixture
def ble_session() -> Generator[MagicMock]:
    """Patch the Bluetooth session used for unconfigured devices."""
    session = MagicMock()
    session.query = AsyncMock(return_value={"model": "L430C"})
    session.wifi_join = AsyncMock()

    @asynccontextmanager
    async def _setup(_hass: HomeAssistant, address: str) -> AsyncIterator[MagicMock]:
        assert address == BLE_ADDRESS
        yield session

    with patch("custom_components.tplink_toolkit.services.setup_session", _setup):
        yield session


async def _call(
    hass: HomeAssistant, service: str, data: dict[str, Any], *, response: bool = True
) -> Any:
    return await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=response
    )


async def test_services_entry_from_menu(hass: HomeAssistant) -> None:
    """The user flow offers the services entry once."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "services"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.services.has_service(DOMAIN, "get_info")


@pytest.mark.usefixtures("toolkit")
async def test_get_info_redacts_and_reports_errors(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """get_info queries each method; unsupported ones report their error."""
    response = await _call(
        hass,
        "get_info",
        {"device_id": tplink.device_id, "methods": ["get_device_info", "get_nope"]},
    )
    assert response["get_device_info"]["mac"] == "**REDACTED**"
    assert response["get_device_info"]["ssid"] == "**REDACTED**"
    assert "error" in response["get_nope"]


@pytest.mark.usefixtures("toolkit")
@pytest.mark.parametrize(
    "method", ["device_reset", "set_qs_info", "multipleRequest", "control_child", "set_device_info"]
)
async def test_get_info_only_reads(hass: HomeAssistant, tplink: FakeTplink, method: str) -> None:
    """Regression: get_info sent device_reset without any confirmation."""
    with pytest.raises(ServiceValidationError):
        await _call(hass, "get_info", {"device_id": tplink.device_id, "methods": [method]})
    assert tplink.calls == []


@pytest.mark.usefixtures("toolkit")
@pytest.mark.parametrize(
    "method", ["device_reset", "set_qs_info", "fw_download", "multipleRequest", "control_child"]
)
async def test_raw_query_refuses_dangerous_and_wrappers(
    hass: HomeAssistant, tplink: FakeTplink, method: str
) -> None:
    """Regression: a batch wrapper could smuggle device_reset past the guard."""
    with pytest.raises(ServiceValidationError, match="not allowed"):
        await _call(
            hass,
            "raw_query",
            {"device_id": tplink.device_id, "method": method, "allow_write": True},
        )
    assert tplink.calls == []


@pytest.mark.usefixtures("toolkit")
async def test_raw_query_reads_and_allowed_writes(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """Reads pass; listed writes need allow_write."""
    response = await _call(
        hass, "raw_query", {"device_id": tplink.device_id, "method": "get_device_info"}
    )
    assert response["result"]["model"] == "L430C"
    with pytest.raises(ServiceValidationError, match="allow_write"):
        await _call(hass, "raw_query", {"device_id": tplink.device_id, "method": "set_device_info"})
    await _call(
        hass,
        "raw_query",
        {
            "device_id": tplink.device_id,
            "method": "set_device_info",
            "params": {"avatar": "bulb"},
            "allow_write": True,
        },
    )
    assert tplink.calls[-1] == ("set_device_info", {"avatar": "bulb"})


@pytest.mark.usefixtures("toolkit")
async def test_child_is_targeted_not_parent(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """Regression: a child device resolved to its parent."""
    await _call(
        hass, "get_info", {"device_id": tplink.child_device_id, "methods": ["get_device_info"]}
    )
    assert tplink.child_calls == [("get_device_info", None)]
    assert tplink.calls == []


@pytest.mark.usefixtures("toolkit")
@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("factory_reset", {"confirm": "RESET"}),
        ("reboot", {}),
        ("change_wifi", {"ssid": "x", "confirm": True}),
        ("scan_wifi", {}),
    ],
)
async def test_device_wide_actions_refuse_children(
    hass: HomeAssistant, tplink: FakeTplink, service: str, data: dict[str, Any]
) -> None:
    """Resetting or moving a child would act on the whole device."""
    with pytest.raises(ServiceValidationError, match="main device"):
        await _call(
            hass,
            service,
            {"device_id": tplink.child_device_id, **data},
            response=service == "scan_wifi",
        )
    assert tplink.calls == []
    assert tplink.child_calls == []


@pytest.mark.usefixtures("toolkit")
async def test_connection_errors_fail_the_call(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """A lost connection fails the whole call rather than one method."""
    tplink.device.protocol.query.side_effect = _ConnectionError("gone")
    with pytest.raises(HomeAssistantError, match="gone"):
        await _call(hass, "get_info", {"device_id": tplink.device_id})


@pytest.mark.usefixtures("toolkit")
async def test_reboot_with_coerced_delay(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """Regression: a float or string delay was rejected."""
    tplink.device.reboot = AsyncMock()
    for delay in (5, 5.0, "5"):
        await _call(hass, "reboot", {"device_id": tplink.device_id, "delay": delay}, response=False)
        tplink.device.reboot.assert_awaited_with(5)


@pytest.mark.usefixtures("toolkit")
async def test_scan_refreshes_and_pages(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """Regression: a connected bulb returned an empty cached list."""
    pages = iter(
        [
            {"ap_list": [{"ssid": "TkVU", "key_type": "wpa2_psk", "signal_level": 2}], "sum": 2},
            {"ap_list": [{"ssid": "R3Vlc3Q=", "key_type": "none", "signal_level": 1}], "sum": 2},
        ]
    )
    requests: list[Any] = []

    async def _scan(request: dict[str, Any]) -> dict[str, Any]:
        requests.append(request["get_wireless_scan_info"])
        return {"get_wireless_scan_info": next(pages)}

    tplink.device.protocol.query.side_effect = _scan
    response = await _call(hass, "scan_wifi", {"device_id": tplink.device_id})
    assert [net["ssid"] for net in response["networks"]] == ["NET", "Guest"]
    assert requests == [{"start_index": 0, "refresh": 1}, {"start_index": 1}]


@pytest.mark.usefixtures("toolkit")
async def test_rules_page_through(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """get_rules reads every page, with the parameters the app sends."""
    pages = iter(
        [
            {"enable": True, "sum": 2, "start_index": 0, "rule_list": [{"id": "a"}]},
            {"enable": True, "sum": 2, "start_index": 1, "rule_list": [{"id": "b"}]},
        ]
    )
    requests: list[Any] = []

    async def _rules(request: dict[str, Any]) -> dict[str, Any]:
        requests.append(request["get_schedule_rules"])
        return {"get_schedule_rules": next(pages)}

    tplink.device.protocol.query.side_effect = _rules
    response = await _call(hass, "get_rules", {"device_id": tplink.device_id, "kind": "schedule"})
    assert response == {
        "rules": {"enable": True, "sum": 2, "rule_list": [{"id": "a"}, {"id": "b"}]}
    }
    assert requests == [
        {"start_index": 0, "schedule_mode": ""},
        {"start_index": 1, "schedule_mode": ""},
    ]


@pytest.mark.usefixtures("toolkit")
async def test_set_rules_enabled(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """Rules are switched on or off together."""
    tplink.replies["set_antitheft_all_enable"] = {}
    await _call(
        hass,
        "set_rules_enabled",
        {"device_id": tplink.device_id, "kind": "antitheft", "enabled": False},
        response=False,
    )
    assert tplink.calls[-1] == ("set_antitheft_all_enable", {"enable": False})


@pytest.mark.usefixtures("toolkit")
@pytest.mark.parametrize(
    ("data", "state"),
    [
        (
            {"brightness": 30, "color_temp_kelvin": 4000},
            {"brightness": 30, "color_temp": 4000, "hue": 0, "saturation": 0},
        ),
        (
            {"brightness": 50, "hue": 120},
            {"brightness": 50, "color_temp": 0, "hue": 120, "saturation": 100},
        ),
        ({"brightness": 10}, {"brightness": 10, "color_temp": 2700, "hue": 0, "saturation": 0}),
    ],
    ids=["white", "color", "default"],
)
async def test_power_on_state_is_complete(
    hass: HomeAssistant, tplink: FakeTplink, data: dict[str, Any], state: dict[str, Any]
) -> None:
    """Regression: the bulb rejected a partial state with -1001."""
    await _call(
        hass,
        "set_power_on_state",
        {"device_id": tplink.device_id, "mode": "custom", **data},
        response=False,
    )
    assert tplink.calls[-1] == (
        "set_device_info",
        {"default_states": {"type": "custom", "state": state}},
    )


@pytest.mark.usefixtures("toolkit")
@pytest.mark.parametrize(
    ("data", "match"),
    [
        ({"mode": "custom"}, "brightness"),
        ({"mode": "last_states", "brightness": 20}, "custom power-on state"),
        ({"mode": "custom", "brightness": 20, "hue": 10, "color_temp_kelvin": 3000}, "not both"),
    ],
    ids=["no-brightness", "last-with-values", "color-and-temp"],
)
async def test_power_on_state_rejects_contradictions(
    hass: HomeAssistant, tplink: FakeTplink, data: dict[str, Any], match: str
) -> None:
    """Regression: conflicting values were silently dropped."""
    with pytest.raises(ServiceValidationError, match=match):
        await _call(
            hass, "set_power_on_state", {"device_id": tplink.device_id, **data}, response=False
        )
    assert tplink.calls == []


@pytest.mark.usefixtures("toolkit")
async def test_factory_reset_needs_confirmation(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """Only the literal RESET confirms a factory reset."""
    for confirm in ("reset", "yes", ""):
        with pytest.raises(ServiceValidationError, match="RESET"):
            await _call(
                hass,
                "factory_reset",
                {"device_id": tplink.device_id, "confirm": confirm},
                response=False,
            )
    assert tplink.calls == []
    await _call(
        hass, "factory_reset", {"device_id": tplink.device_id, "confirm": "RESET"}, response=False
    )
    # The device must answer first, so an unreachable one is not "reset".
    assert tplink.calls == [("get_device_info", None), ("device_reset", None)]


@pytest.mark.usefixtures("toolkit")
async def test_change_wifi(hass: HomeAssistant, tplink: FakeTplink, ble_session: MagicMock) -> None:
    """Changing networks needs confirmation and works on both targets."""
    with pytest.raises(ServiceValidationError, match="confirm"):
        await _call(
            hass,
            "change_wifi",
            {"device_id": tplink.device_id, "ssid": "Other", "password": "pw", "confirm": False},
            response=False,
        )
    await _call(
        hass,
        "change_wifi",
        {"device_id": tplink.device_id, "ssid": "Other", "password": "pw", "confirm": True},
        response=False,
    )
    tplink.device.wifi_join.assert_awaited_once_with("Other", "pw", "wpa2_psk")
    await _call(
        hass,
        "change_wifi",
        {"ble_address": BLE_ADDRESS.lower(), "ssid": "Open", "confirm": True},
        response=False,
    )
    ble_session.wifi_join.assert_awaited_once_with("Open", "", "none")


@pytest.mark.usefixtures("toolkit")
async def test_ble_target_is_normalized(hass: HomeAssistant, ble_session: MagicMock) -> None:
    """Regression: differently written addresses got separate locks."""
    await _call(
        hass, "get_info", {"ble_address": "aa-bb-cc-dd-ee-ff", "methods": ["get_device_info"]}
    )
    ble_session.query.assert_awaited_once_with("get_device_info")
    with pytest.raises(Exception, match="invalid Bluetooth address"):
        await _call(hass, "get_info", {"ble_address": "nope"})


@pytest.mark.usefixtures("toolkit")
async def test_target_validation(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """Exactly one target is required; unknown and foreign devices are rejected."""
    for data in ({}, {"device_id": "", "ble_address": ""}):
        with pytest.raises(ServiceValidationError, match="either a device"):
            await _call(hass, "get_info", data)
    with pytest.raises(ServiceValidationError, match="either a device"):
        await _call(hass, "get_info", {"device_id": tplink.device_id, "ble_address": BLE_ADDRESS})
    with pytest.raises(ServiceValidationError, match="not found"):
        await _call(hass, "get_info", {"device_id": "nope"})
    other = MockConfigEntry(domain="hue")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("hue", "x")}
    )
    with pytest.raises(ServiceValidationError, match="TP-Link integration"):
        await _call(hass, "get_info", {"device_id": device.id})


@pytest.mark.usefixtures("toolkit")
async def test_result_events(hass: HomeAssistant, tplink: FakeTplink) -> None:
    """Every call fires a result event, like zha-toolkit."""
    events = async_capture_events(hass, "tplink_toolkit_result")
    await _call(hass, "get_info", {"device_id": tplink.device_id, "methods": ["get_device_info"]})
    with pytest.raises(ServiceValidationError):
        await _call(
            hass, "factory_reset", {"device_id": tplink.device_id, "confirm": "no"}, response=False
        )
    await hass.async_block_till_done()
    assert [(e.data["service"], e.data["success"]) for e in events] == [
        ("get_info", True),
        ("factory_reset", False),
    ]
    assert events[0].data["device_id"] == tplink.device_id
    assert "RESET" in events[1].data["error"]


@pytest.mark.usefixtures("toolkit")
@pytest.mark.parametrize(
    ("service", "extra"),
    [
        ("get_info", {}),
        ("raw_query", {"method": "get_device_info"}),
        ("scan_wifi", {}),
        ("set_power_on_state", {"mode": "last_states"}),
        ("factory_reset", {"confirm": "RESET"}),
    ],
)
async def test_bluetooth_connect_failure_is_translated(
    hass: HomeAssistant, service: str, extra: dict[str, Any]
) -> None:
    """Regression: a failed Bluetooth connect leaked a raw error and fired no event."""

    @asynccontextmanager
    async def _unreachable(_hass: HomeAssistant, _address: str) -> AsyncIterator[MagicMock]:
        msg = "no proxy in range"
        raise DeviceNotReachableError(msg)
        yield MagicMock()  # pragma: no cover - makes this a generator

    events = async_capture_events(hass, "tplink_toolkit_result")
    with (
        patch("custom_components.tplink_toolkit.services.setup_session", _unreachable),
        pytest.raises(HomeAssistantError, match="no proxy in range") as raised,
    ):
        await _call(
            hass,
            service,
            {"ble_address": BLE_ADDRESS, **extra},
            response=service not in ("factory_reset", "set_power_on_state"),
        )
    assert raised.value.translation_key == "device_error"
    await hass.async_block_till_done()
    assert [(e.data["service"], e.data["success"]) for e in events] == [(service, False)]


@pytest.mark.usefixtures("toolkit")
@pytest.mark.parametrize(
    ("service", "extra"),
    [
        ("raw_query", {"method": "get_device_info"}),
        ("reboot", {}),
        ("factory_reset", {"confirm": "RESET"}),
        ("change_wifi", {"ssid": "x", "confirm": True}),
    ],
)
async def test_changing_actions_need_an_admin(
    hass: HomeAssistant, hass_read_only_user: MockUser, service: str, extra: dict[str, Any]
) -> None:
    """Only administrators may change, reset or restart devices."""
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"ble_address": BLE_ADDRESS, **extra},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
            return_response=service == "raw_query",
        )

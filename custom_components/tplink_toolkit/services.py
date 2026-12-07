"""Power-user actions for TP-Link Tapo devices.

Each action targets either a device of the TP-Link integration (``device_id``)
or, where it makes sense, a device still waiting for setup (``ble_address``),
reached over Bluetooth. Every call fires a ``tplink_toolkit_result`` event, so
automations can react to the outcome.
"""

from __future__ import annotations

import base64
import logging
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

import homeassistant.helpers.config_validation as cv
import probatio
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service
from kasa.exceptions import KasaException, _ConnectionError
from kasa.exceptions import TimeoutError as KasaTimeoutError

from .const import DOMAIN
from .policy import MethodAccess, method_access
from .provisioning import setup_session
from .reboot import RebootRoute, async_factory_reset, async_reboot
from .target import normalize_ble_address, resolve_tplink_device

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from homeassistant.util.json import JsonObjectType, JsonValueType

_LOGGER = logging.getLogger(__name__)

EVENT_RESULT: Final = f"{DOMAIN}_result"

ATTR_BLE_ADDRESS: Final = "ble_address"
ATTR_METHOD: Final = "method"
ATTR_PARAMS: Final = "params"
ATTR_ALLOW_WRITE: Final = "allow_write"
ATTR_METHODS: Final = "methods"
ATTR_REDACT: Final = "redact"
ATTR_DELAY: Final = "delay"
ATTR_KIND: Final = "kind"
ATTR_ENABLED: Final = "enabled"
ATTR_MODE: Final = "mode"
ATTR_BRIGHTNESS: Final = "brightness"
ATTR_COLOR_TEMP: Final = "color_temp_kelvin"
ATTR_HUE: Final = "hue"
ATTR_SATURATION: Final = "saturation"
ATTR_CONFIRM: Final = "confirm"
ATTR_SSID: Final = "ssid"
ATTR_PASSWORD: Final = "password"  # noqa: S105 - field name, not a secret
ATTR_KEY_TYPE: Final = "key_type"

SERVICE_GET_INFO: Final = "get_info"
SERVICE_RAW_QUERY: Final = "raw_query"
SERVICE_REBOOT: Final = "reboot"
SERVICE_SCAN_WIFI: Final = "scan_wifi"
SERVICE_GET_RULES: Final = "get_rules"
SERVICE_SET_RULES_ENABLED: Final = "set_rules_enabled"
SERVICE_SET_POWER_ON_STATE: Final = "set_power_on_state"
SERVICE_FACTORY_RESET: Final = "factory_reset"
SERVICE_CHANGE_WIFI: Final = "change_wifi"

#: Typed by the user to confirm a factory reset.
RESET_CONFIRMATION: Final = "RESET"
#: Color temperature of a custom white power-on state when none is given.
DEFAULT_COLOR_TEMP: Final = 2700
#: Upper bound for result pages, as a guard against a looping device.
MAX_PAGES: Final = 32

DEFAULT_INFO_METHODS: Final = (
    "get_device_info",
    "get_device_running_info",
    "get_device_usage",
    "get_device_time",
    "component_nego",
    "get_latest_fw",
    "get_auto_update_info",
    "get_connect_cloud_state",
    "get_next_event",
)

#: Values replaced in get_info responses unless redaction is turned off.
REDACTED_KEYS: Final = frozenset(
    {
        "mac",
        "device_mac",
        "device_id",
        "hw_id",
        "oem_id",
        "owner",
        "ssid",
        "bssid",
        "ip",
        "latitude",
        "longitude",
        "nickname",
    }
)


class RuleKind(StrEnum):
    """Kinds of rules stored on the device."""

    SCHEDULE = "schedule"
    COUNTDOWN = "countdown"
    ANTITHEFT = "antitheft"


#: Rule kinds whose rules can be switched on or off together.
TOGGLEABLE_RULES: Final = (RuleKind.SCHEDULE, RuleKind.ANTITHEFT)


class PowerOnMode(StrEnum):
    """What the device does when power returns."""

    LAST_STATE = "last_states"
    CUSTOM = "custom"


class Session(Protocol):
    """What the actions need from a device connection."""

    async def query(self, method: str, params: JsonValueType = None) -> JsonObjectType:
        """Send one method and return its result."""


class _WifiSession:
    """Adapter giving a TP-Link integration device the Session interface."""

    def __init__(self, device: object) -> None:
        self._device = device

    async def query(self, method: str, params: JsonValueType = None) -> JsonObjectType:
        response = await self._device.protocol.query({method: params})  # type: ignore[attr-defined]
        result = response.get(method)
        return result if isinstance(result, dict) else {}


def _error(*, key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


def _device_error(ex: Exception) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="device_error",
        translation_placeholders={"error": str(ex)},
    )


@asynccontextmanager
async def _session(
    hass: HomeAssistant, call: ServiceCall, *, allow_child: bool = True
) -> AsyncIterator[Session]:
    """Open a connection to the call's target."""
    device_id: str = call.data.get(ATTR_DEVICE_ID) or ""
    address: str = call.data.get(ATTR_BLE_ADDRESS) or ""
    if bool(device_id) == bool(address):
        raise _error(key="one_target")
    if device_id:
        target = resolve_tplink_device(hass, device_id)
        if target.is_child and not allow_child:
            raise _error(key="child_not_supported")
        yield _WifiSession(target.device)
        return
    try:
        async with setup_session(hass, address) as session:
            yield session
    except KasaException as ex:
        # Connecting or logging in failed; errors of the action itself were
        # already translated where they happened.
        raise _device_error(ex) from ex


async def _query(session: Session, method: str, params: JsonValueType = None) -> JsonObjectType:
    try:
        return await session.query(method, params)
    except KasaException as ex:
        raise _device_error(ex) from ex


def _redact(value: JsonValueType) -> JsonValueType:
    if isinstance(value, dict):
        return {k: "**REDACTED**" if k in REDACTED_KEYS else _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _require_access(method: str, *, allow_write: bool) -> None:
    access = method_access(method)
    if access is MethodAccess.REFUSED:
        raise _error(key="method_refused", method=method)
    if access is MethodAccess.WRITE and not allow_write:
        raise _error(key="write_not_allowed", method=method)


async def _get_info(hass: HomeAssistant, call: ServiceCall) -> JsonObjectType:
    methods: list[str] = call.data.get(ATTR_METHODS) or list(DEFAULT_INFO_METHODS)
    for method in methods:
        _require_access(method, allow_write=False)
    results: JsonObjectType = {}
    async with _session(hass, call) as session:
        for method in methods:
            try:
                results[method] = await session.query(method)
            except KasaException as ex:
                if getattr(ex, "error_code", None) is None:
                    # The connection failed rather than this one method.
                    raise _device_error(ex) from ex
                results[method] = {"error": str(ex)}
    if call.data[ATTR_REDACT]:
        return {key: _redact(value) for key, value in results.items()}
    return results


async def _raw_query(hass: HomeAssistant, call: ServiceCall) -> JsonObjectType:
    method: str = call.data[ATTR_METHOD]
    _require_access(method, allow_write=call.data[ATTR_ALLOW_WRITE])
    async with _session(hass, call) as session:
        return {"result": await _query(session, method, call.data.get(ATTR_PARAMS))}


async def _reboot(hass: HomeAssistant, call: ServiceCall) -> JsonObjectType:
    delay: int = call.data[ATTR_DELAY]
    device_id: str = call.data.get(ATTR_DEVICE_ID) or ""
    address: str = call.data.get(ATTR_BLE_ADDRESS) or ""
    if bool(device_id) == bool(address):
        raise _error(key="one_target")
    if address:
        try:
            async with setup_session(hass, address) as session:
                await session.reboot(delay)
        except KasaException as ex:
            raise _device_error(ex) from ex
        return {"route": RebootRoute.BLUETOOTH.value}
    target = resolve_tplink_device(hass, device_id)
    if target.is_child:
        raise _error(key="child_not_supported")
    return {"route": (await async_reboot(hass, target, delay)).value}


def _network(ap: JsonValueType) -> JsonObjectType:
    if not isinstance(ap, dict):
        return {}
    ssid = ap.get("ssid")
    try:
        name = base64.b64decode(ssid).decode() if isinstance(ssid, str) else ""
    except ValueError, UnicodeDecodeError:
        name = ""
    return {"ssid": name, "key_type": ap.get("key_type"), "signal_level": ap.get("signal_level")}


async def _scan_wifi(hass: HomeAssistant, call: ServiceCall) -> JsonObjectType:
    networks: list[JsonValueType] = []
    async with _session(hass, call, allow_child=False) as session:
        # A connected device returns its empty cached list unless asked to
        # refresh; this is fixed in python-kasa but not yet released.
        params: JsonObjectType = {"start_index": 0, "refresh": 1}
        for _ in range(MAX_PAGES):
            page = await _query(session, "get_wireless_scan_info", params)
            ap_list = page.get("ap_list")
            if not isinstance(ap_list, list) or not ap_list:
                break
            networks.extend(_network(ap) for ap in ap_list)
            total = page.get("sum")
            if not isinstance(total, int) or len(networks) >= total:
                break
            params = {"start_index": len(networks)}
    return {"networks": networks}


async def _get_rules(hass: HomeAssistant, call: ServiceCall) -> JsonObjectType:
    kind = RuleKind(call.data[ATTR_KIND])
    rules: list[JsonValueType] = []
    page: JsonObjectType = {}
    async with _session(hass, call) as session:
        for _ in range(MAX_PAGES):
            params: JsonObjectType = {"start_index": len(rules)}
            if kind is RuleKind.SCHEDULE:
                params["schedule_mode"] = ""
            page = await _query(session, f"get_{kind}_rules", params)
            rule_list = page.get("rule_list")
            if not isinstance(rule_list, list) or not rule_list:
                break
            rules.extend(rule_list)
            total = page.get("sum")
            if not isinstance(total, int) or len(rules) >= total:
                break
    summary = {key: value for key, value in page.items() if key not in ("rule_list", "start_index")}
    return {"rules": {**summary, "rule_list": rules}}


async def _set_rules_enabled(hass: HomeAssistant, call: ServiceCall) -> None:
    kind = RuleKind(call.data[ATTR_KIND])
    async with _session(hass, call) as session:
        await _query(session, f"set_{kind}_all_enable", {"enable": call.data[ATTR_ENABLED]})


def power_on_state(
    mode: PowerOnMode,
    *,
    brightness: int | None = None,
    color_temp: int | None = None,
    hue: int | None = None,
    saturation: int | None = None,
) -> JsonObjectType:
    """Build ``default_states``; the device rejects a partial state with -1001."""
    is_color = hue is not None or saturation is not None
    if mode is PowerOnMode.LAST_STATE:
        if brightness is not None or color_temp is not None or is_color:
            raise _error(key="last_state_no_values")
        return {"type": mode.value}
    if brightness is None:
        raise _error(key="custom_needs_brightness")
    if is_color and color_temp is not None:
        raise _error(key="color_or_temperature")
    # A color state has color temperature 0; a white state hue and saturation 0.
    return {
        "type": mode.value,
        "state": {
            "brightness": brightness,
            "color_temp": 0 if is_color else (color_temp or DEFAULT_COLOR_TEMP),
            "hue": hue or 0,
            "saturation": saturation if saturation is not None else (100 if is_color else 0),
        },
    }


async def _set_power_on_state(hass: HomeAssistant, call: ServiceCall) -> None:
    default_states = power_on_state(
        PowerOnMode(call.data[ATTR_MODE]),
        brightness=call.data.get(ATTR_BRIGHTNESS),
        color_temp=call.data.get(ATTR_COLOR_TEMP),
        hue=call.data.get(ATTR_HUE),
        saturation=call.data.get(ATTR_SATURATION),
    )
    async with _session(hass, call) as session:
        await _query(session, "set_device_info", {"default_states": default_states})


async def _factory_reset(hass: HomeAssistant, call: ServiceCall) -> None:
    if call.data[ATTR_CONFIRM] != RESET_CONFIRMATION:
        raise _error(key="confirm_reset")
    device_id: str = call.data.get(ATTR_DEVICE_ID) or ""
    if device_id and not call.data.get(ATTR_BLE_ADDRESS):
        target = resolve_tplink_device(hass, device_id)
        if target.is_child:
            raise _error(key="child_not_supported")
        await async_factory_reset(target.device)
        return
    async with _session(hass, call, allow_child=False) as session:
        # Logging in proved the device reachable; it may erase itself without
        # answering the reset.
        try:
            await session.query("device_reset")
        except (_ConnectionError, KasaTimeoutError) as ex:
            _LOGGER.debug("No answer to device_reset, assuming it worked: %s", ex)
        except KasaException as ex:
            raise _device_error(ex) from ex


async def _change_wifi(hass: HomeAssistant, call: ServiceCall) -> None:
    if not call.data[ATTR_CONFIRM]:
        raise _error(key="confirm_wifi")
    ssid: str = call.data[ATTR_SSID]
    password: str = call.data[ATTR_PASSWORD]
    key_type = call.data[ATTR_KEY_TYPE] if password else "none"
    device_id: str = call.data.get(ATTR_DEVICE_ID) or ""
    address: str = call.data.get(ATTR_BLE_ADDRESS) or ""
    if bool(device_id) == bool(address):
        raise _error(key="one_target")
    try:
        if device_id:
            target = resolve_tplink_device(hass, device_id)
            if target.is_child:
                raise _error(key="child_not_supported")
            # python-kasa's path for a connected device; it switches networks at
            # once and does not answer.
            await target.device.wifi_join(ssid, password, key_type)
            return
        async with setup_session(hass, address) as session:
            await session.wifi_join(ssid, password, key_type)
    except KasaException as ex:
        raise _device_error(ex) from ex


_TARGET = {
    probatio.Optional(ATTR_DEVICE_ID): cv.string,
    probatio.Optional(ATTR_BLE_ADDRESS): probatio.All(cv.string, normalize_ble_address),
}
_DEVICE_ONLY = {probatio.Required(ATTR_DEVICE_ID): cv.string}

SCHEMAS: Final[dict[str, probatio.Schema]] = {
    SERVICE_GET_INFO: probatio.Schema(
        {
            **_TARGET,
            probatio.Optional(ATTR_METHODS): [cv.string],
            probatio.Optional(ATTR_REDACT, default=True): cv.boolean,
        }
    ),
    SERVICE_RAW_QUERY: probatio.Schema(
        {
            **_TARGET,
            probatio.Required(ATTR_METHOD): cv.string,
            probatio.Optional(ATTR_PARAMS): dict,
            probatio.Optional(ATTR_ALLOW_WRITE, default=False): cv.boolean,
        }
    ),
    SERVICE_REBOOT: probatio.Schema(
        {
            **_TARGET,
            # With 0 the device restarts without answering, which would look
            # like a failure and trigger the Bluetooth fallback.
            probatio.Optional(ATTR_DELAY, default=1): probatio.All(
                probatio.Coerce(float), probatio.Coerce(int), probatio.Range(1, 300)
            ),
        }
    ),
    SERVICE_SCAN_WIFI: probatio.Schema(_TARGET),
    SERVICE_GET_RULES: probatio.Schema(
        {**_DEVICE_ONLY, probatio.Required(ATTR_KIND): probatio.In([k.value for k in RuleKind])}
    ),
    SERVICE_SET_RULES_ENABLED: probatio.Schema(
        {
            **_DEVICE_ONLY,
            probatio.Required(ATTR_KIND): probatio.In([k.value for k in TOGGLEABLE_RULES]),
            probatio.Required(ATTR_ENABLED): cv.boolean,
        }
    ),
    SERVICE_SET_POWER_ON_STATE: probatio.Schema(
        {
            **_TARGET,
            probatio.Required(ATTR_MODE): probatio.In([m.value for m in PowerOnMode]),
            probatio.Optional(ATTR_BRIGHTNESS): probatio.All(
                probatio.Coerce(int), probatio.Range(1, 100)
            ),
            probatio.Optional(ATTR_COLOR_TEMP): probatio.All(
                probatio.Coerce(int), probatio.Range(2500, 6500)
            ),
            probatio.Optional(ATTR_HUE): probatio.All(probatio.Coerce(int), probatio.Range(0, 360)),
            probatio.Optional(ATTR_SATURATION): probatio.All(
                probatio.Coerce(int), probatio.Range(0, 100)
            ),
        }
    ),
    SERVICE_FACTORY_RESET: probatio.Schema({**_TARGET, probatio.Required(ATTR_CONFIRM): cv.string}),
    SERVICE_CHANGE_WIFI: probatio.Schema(
        {
            **_TARGET,
            probatio.Required(ATTR_SSID): cv.string,
            probatio.Optional(ATTR_PASSWORD, default=""): cv.string,
            probatio.Optional(ATTR_KEY_TYPE, default="wpa2_psk"): probatio.In(
                ["wpa2_psk", "wpa_psk", "wpa3_sae", "none"]
            ),
            probatio.Required(ATTR_CONFIRM): cv.boolean,
        }
    ),
}

type _Handler = Callable[[HomeAssistant, ServiceCall], Awaitable[ServiceResponse]]

_HANDLERS: Final[dict[str, tuple[_Handler, SupportsResponse]]] = {
    SERVICE_GET_INFO: (_get_info, SupportsResponse.ONLY),
    SERVICE_RAW_QUERY: (_raw_query, SupportsResponse.ONLY),
    SERVICE_REBOOT: (_reboot, SupportsResponse.OPTIONAL),
    SERVICE_SCAN_WIFI: (_scan_wifi, SupportsResponse.ONLY),
    SERVICE_GET_RULES: (_get_rules, SupportsResponse.ONLY),
    SERVICE_SET_RULES_ENABLED: (_set_rules_enabled, SupportsResponse.NONE),
    SERVICE_SET_POWER_ON_STATE: (_set_power_on_state, SupportsResponse.NONE),
    SERVICE_FACTORY_RESET: (_factory_reset, SupportsResponse.NONE),
    SERVICE_CHANGE_WIFI: (_change_wifi, SupportsResponse.NONE),
}


def _event_target(call: ServiceCall) -> JsonObjectType:
    return {key: call.data[key] for key in (ATTR_DEVICE_ID, ATTR_BLE_ADDRESS) if key in call.data}


#: Actions that change or interrupt a device; only administrators may call them.
ADMIN_SERVICES: Final = frozenset(
    {
        SERVICE_RAW_QUERY,
        SERVICE_REBOOT,
        SERVICE_FACTORY_RESET,
        SERVICE_CHANGE_WIFI,
        SERVICE_SET_POWER_ON_STATE,
        SERVICE_SET_RULES_ENABLED,
    }
)


def async_register_services(hass: HomeAssistant) -> None:
    """Register the toolkit's actions."""
    for name, (handler, supports_response) in _HANDLERS.items():

        async def _call(
            call: ServiceCall, name: str = name, handler: _Handler = handler
        ) -> ServiceResponse:
            try:
                result = await handler(hass, call)
            except Exception as ex:
                hass.bus.async_fire(
                    EVENT_RESULT,
                    {"service": name, **_event_target(call), "success": False, "error": str(ex)},
                )
                raise
            hass.bus.async_fire(
                EVENT_RESULT, {"service": name, **_event_target(call), "success": True}
            )
            return result

        if name in ADMIN_SERVICES:
            async_register_admin_service(
                hass, DOMAIN, name, _call, SCHEMAS[name], supports_response
            )
        else:
            hass.services.async_register(
                DOMAIN, name, _call, schema=SCHEMAS[name], supports_response=supports_response
            )

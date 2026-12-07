"""Config flow that puts unconfigured TP-Link devices on Wi-Fi over Bluetooth."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import probatio
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_clear_address_from_match_history,
    async_discovered_service_info,
    async_last_service_info,
    async_rediscover_address,
)
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, FlowType
from homeassistant.const import CONF_PASSWORD
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from kasa.exceptions import KasaException

from .ble_link import (
    is_online_in_tplink,
    remember_ble_address,
    tplink_device_by_mac,
    tplink_entry_for_ble,
)
from .const import CONF_ADDRESS, CONF_SSID, DOMAIN, SERVICES_UNIQUE_ID
from .kasa_ble import SERVICE_UUID, BleAdvertisement, WifiJoinTimeoutError
from .provisioning import (
    DeviceNotReachableError,
    Handover,
    HandoverResult,
    async_add_to_tplink,
    setup_session,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from kasa.device import WifiNetwork

_LOGGER = logging.getLogger(__name__)

_OPEN_KEY_TYPE = "none"
_DEFAULT_KEY_TYPE = "wpa2_psk"
#: How long the device gets to join the network.
_JOIN_TIMEOUT = 60.0
#: How long a known device gets to finish booting before it is offered for setup.
_BOOT_RECHECK_DELAY = 20.0


class WifiJoinFailedError(KasaException):
    """The device did not connect to the network in time."""


class JoinUnverifiedError(KasaException):
    """The Bluetooth link was lost after the credentials were sent."""


#: Address an unconnected device reports.
_NO_ADDRESS = "0.0.0.0"  # noqa: S104 - compared against, never bound


def _advertisement(info: BluetoothServiceInfoBleak) -> BleAdvertisement:
    return BleAdvertisement.from_service_data(info.service_data.get(SERVICE_UUID, b""))


def _skip_reason(info: BluetoothServiceInfoBleak) -> str | None:
    """Return why the device does not need setup, or None if it does."""
    adv = _advertisement(info)
    if not adv.uses_srp_login:
        return "not_supported"
    if adv.is_bound:
        return "already_bound"
    if not adv.needs_wifi:
        return "already_on_wifi"
    return None


class TplinkToolkitConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up Wi-Fi on a TP-Link device waiting for Bluetooth onboarding."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with no device selected."""
        self._address = ""
        self._name = ""
        self._networks: dict[str, WifiNetwork] = {}
        self._ssid = ""
        self._password = ""
        self._host = ""
        self._wifi_mac = ""
        self._task: asyncio.Task[None] | None = None
        self._progress_shown = False
        self._error = ""
        self._handover = HandoverResult(Handover.FAILED)

    def _abort_skipped(self, address: str, reason: str) -> ConfigFlowResult:
        # Bluetooth matching remembers which service data it saw per address,
        # not its value, so forget the device; after a factory reset it is
        # discovered again.
        async_clear_address_from_match_history(self.hass, address)
        return self.async_abort(reason=reason)

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a device found by the Bluetooth integration."""
        reason = _skip_reason(discovery_info)
        known = tplink_entry_for_ble(self.hass, discovery_info.address)
        if reason is None and known is not None:
            # A set-up device advertises "needs setup" for a few seconds while
            # it boots. If TP-Link reaches it, it is set up; if not, it may be
            # back from a power cut, so look at its advertisement again later.
            if is_online_in_tplink(known):
                reason = "already_on_wifi"
            else:
                await asyncio.sleep(_BOOT_RECHECK_DELAY)
                latest = async_last_service_info(
                    self.hass, discovery_info.address, connectable=True
                )
                reason = _skip_reason(latest or discovery_info)
        _LOGGER.debug(
            "Discovered %s (%s), %s",
            discovery_info.name,
            discovery_info.address,
            f"skipped: {reason}" if reason else "needs setup",
        )
        if reason:
            return self._abort_skipped(discovery_info.address, reason)
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self._name = discovery_info.name
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - HA step signature
    ) -> ConfigFlowResult:
        """Offer device setup, and the services entry while it does not exist."""
        if SERVICES_UNIQUE_ID in self._async_current_ids(include_ignore=False):
            return await self.async_step_device()
        return self.async_show_menu(step_id="user", menu_options=["device", "services"])

    async def async_step_services(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - HA step signature
    ) -> ConfigFlowResult:
        """Create the entry that enables the toolkit's services."""
        await self.async_set_unique_id(SERVICES_UNIQUE_ID)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="TP-Link Toolkit", data={})

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Let the user pick one of the devices waiting for setup."""
        ignored = self._async_current_ids(include_ignore=True)
        candidates = {
            info.address: info.name
            for info in async_discovered_service_info(self.hass, connectable=True)
            if info.address not in ignored and _skip_reason(info) is None
        }
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            if address not in candidates:
                return self.async_abort(reason="no_devices_found")
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._address = address
            self._name = candidates[address]
            return await self.async_step_scan()
        if not candidates:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(
            step_id="device",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ADDRESS): probatio.In(
                        {addr: f"{name} ({addr})" for addr, name in candidates.items()}
                    )
                }
            ),
        )

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm setting up a discovered device."""
        if user_input is not None:
            # A configured device looks unconfigured while it boots, so check
            # what it advertises now rather than at discovery.
            latest = async_last_service_info(self.hass, self._address, connectable=True)
            if latest is not None and (reason := _skip_reason(latest)):
                return self._abort_skipped(self._address, reason)
            return await self.async_step_scan()
        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": self._name},
        )

    async def async_step_scan(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - HA step signature
    ) -> ConfigFlowResult:
        """Ask the device which networks it can see."""
        if progress := self._progress("scan", self._async_scan):
            return progress
        return await self._next_step("retry_scan" if self._error else "wifi")

    async def async_step_retry_scan(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer another attempt after the device could not be reached."""
        if user_input is not None:
            return await self.async_step_scan()
        return self.async_show_form(
            step_id="retry_scan",
            errors={"base": self._error},
            description_placeholders={"name": self._name},
        )

    async def async_step_wifi(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the network and its password."""
        errors = {"base": self._error} if self._error else {}
        if user_input is not None:
            self._ssid = user_input[CONF_SSID]
            self._password = user_input.get(CONF_PASSWORD, "")
            if not self._password and self._key_type() != _OPEN_KEY_TYPE:
                errors = {CONF_PASSWORD: "password_required"}
            else:
                return await self.async_step_join()
        options = sorted(self._networks, key=lambda ssid: -(self._networks[ssid].signal_level or 0))
        schema = probatio.Schema(
            {
                probatio.Required(CONF_SSID): SelectSelector(
                    SelectSelectorConfig(options=options, custom_value=True)
                ),
                probatio.Optional(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="wifi",
            data_schema=self.add_suggested_values_to_schema(
                schema, {CONF_SSID: self._ssid} if self._ssid else {}
            ),
            errors=errors,
            description_placeholders={"name": self._name},
        )

    async def async_step_join(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - HA step signature
    ) -> ConfigFlowResult:
        """Send the credentials and wait for the device to connect."""
        if progress := self._progress("join", self._async_join):
            return progress
        return await self._next_step("wifi" if self._error else "handover")

    async def async_step_handover(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - HA step signature
    ) -> ConfigFlowResult:
        """Add the device to the TP-Link integration by its new address.

        This waits for the device to come up and retries, which can take a
        minute, so it runs as a progress step rather than inside one request.
        """
        if progress := self._progress("handover", self._async_handover):
            return progress
        return await self._next_step("handover_done")

    async def _async_handover(self) -> None:
        self._abort_other_flows()
        # Forget the device, so it is offered again after a factory reset.
        async_clear_address_from_match_history(self.hass, self._address)
        try:
            result = await async_add_to_tplink(self.hass, self._host)
        except Exception:
            # The device is on Wi-Fi either way; tell the user its address.
            _LOGGER.exception("Handing %s over to TP-Link failed", self._name)
            result = HandoverResult(Handover.FAILED)
        if (
            result.outcome is Handover.ALREADY_CONFIGURED
            and self._wifi_mac
            and tplink_device_by_mac(self.hass, self._wifi_mac) is None
        ):
            # TP-Link matched an entry by address only; another device held
            # this address before, so the new one was not added.
            _LOGGER.warning("%s was mistaken for another device at %s", self._name, self._host)
            result = HandoverResult(Handover.FAILED)
        if self._wifi_mac and result.outcome in (Handover.ADDED, Handover.ALREADY_CONFIGURED):
            # Lets the device be restarted over Bluetooth later.
            remember_ble_address(self.hass, self._wifi_mac, self._address)
        self._handover = result
        # Offer it again to other integrations now that it is on Wi-Fi, e.g.
        # TP-Link Bluetooth. Matching ignores changed advertisement contents.
        async_rediscover_address(self.hass, self._address)

    async def async_step_handover_done(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - HA step signature
    ) -> ConfigFlowResult:
        """Tell the user how the handover went."""
        result = self._handover
        placeholders = {"name": self._name, "ssid": self._ssid, "host": self._host}
        if result.outcome is Handover.NEEDS_INPUT and result.flow_id:
            return self.async_abort(
                reason="continue_in_tplink",
                description_placeholders=placeholders,
                next_flow=(FlowType.CONFIG_FLOW, result.flow_id),
            )
        reasons = {
            Handover.ADDED: "added",
            Handover.ALREADY_CONFIGURED: "already_in_tplink",
        }
        return self.async_abort(
            reason=reasons.get(result.outcome, "on_wifi"),
            description_placeholders=placeholders,
        )

    def _progress(
        self, step_id: str, work: Callable[[], Awaitable[None]]
    ) -> ConfigFlowResult | None:
        """Show a progress screen while *work* runs; return None once it is done."""
        if self._task is None:
            self._error = ""
            self._task = self.hass.async_create_task(self._async_guarded(work))
        if not self._task.done():
            self._progress_shown = True
            return self.async_show_progress(
                step_id=step_id,
                progress_action=step_id,
                progress_task=self._task,
                description_placeholders={"name": self._name, "ssid": self._ssid},
            )
        self._task = None
        return None

    async def _next_step(self, step_id: str) -> ConfigFlowResult:
        if self._progress_shown:
            self._progress_shown = False
            return self.async_show_progress_done(next_step_id=step_id)
        # The task finished before a progress screen was shown.
        step: Callable[[], Awaitable[ConfigFlowResult]] = getattr(self, f"async_step_{step_id}")
        return await step()

    async def _async_guarded(self, work: Callable[[], Awaitable[None]]) -> None:
        """Run *work*, turning every failure into a form error.

        A task that raises would leave the progress screen spinning, so this
        never raises; cancellation still propagates.
        """
        try:
            await work()
        except DeviceNotReachableError as ex:
            _LOGGER.warning("Could not reach %s: %s", self._name, ex)
            self._error = "not_reachable"
        except WifiJoinFailedError as ex:
            _LOGGER.info("%s did not join %s: %s", self._name, self._ssid, ex)
            self._error = "join_failed"
        except JoinUnverifiedError as ex:
            _LOGGER.warning("Lost %s while it joined %s: %s", self._name, self._ssid, ex)
            self._error = "join_unverified"
        except (KasaException, TimeoutError) as ex:
            _LOGGER.warning("Bluetooth setup of %s failed: %s", self._name, ex)
            self._error = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error setting up %s", self._name)
            self._error = "unknown"

    async def _async_scan(self) -> None:
        async with setup_session(self.hass, self._address) as session:
            networks = await session.wifi_scan()
        # Keep the strongest entry per SSID; the device lists each access point.
        for network in sorted(networks, key=lambda net: net.signal_level or 0):
            if network.ssid:
                self._networks[network.ssid] = network

    def _key_type(self) -> str:
        network = self._networks.get(self._ssid)
        return str(network.key_type) if network and network.key_type else _DEFAULT_KEY_TYPE

    async def _async_join(self) -> None:
        key_type = self._key_type() if self._password else _OPEN_KEY_TYPE
        try:
            async with setup_session(self.hass, self._address) as session:
                await session.wifi_join(self._ssid, self._password, key_type)
                try:
                    await session.wait_for_wifi(timeout=_JOIN_TIMEOUT)
                    info = await session.get_device_info()
                except WifiJoinTimeoutError as ex:
                    raise WifiJoinFailedError(str(ex)) from ex
                except KasaException as ex:
                    # The device may drop Bluetooth once it is on Wi-Fi.
                    raise JoinUnverifiedError(str(ex)) from ex
        finally:
            self._password = ""
        wifi_mac = info.get("mac")
        self._wifi_mac = wifi_mac if isinstance(wifi_mac, str) else ""
        host = info.get("ip")
        if not isinstance(host, str) or not host or host == _NO_ADDRESS:
            # Only the address: the rest of the reply holds IDs and the SSID.
            msg = f"The device reported no address: {host!r}"
            raise KasaException(msg)
        self._host = host

    def _abort_other_flows(self) -> None:
        """Abort other flows for this device, e.g. its discovery card."""
        for flow in self.hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, match_context={"unique_id": self._address}
        ):
            if flow["flow_id"] != self.flow_id:
                self.hass.config_entries.flow.async_abort(flow["flow_id"])

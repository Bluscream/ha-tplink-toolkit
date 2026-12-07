"""Tests for the Bluetooth session helper and the TP-Link handover."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.exc import BleakError
from homeassistant.data_entry_flow import FlowResultType

from custom_components.tplink_toolkit import provisioning
from custom_components.tplink_toolkit.provisioning import (
    DeviceNotReachableError,
    Handover,
    async_add_to_tplink,
    setup_session,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator

    from homeassistant.core import HomeAssistant

ADDRESS = "02:00:00:00:10:45"
MODULE = "custom_components.tplink_toolkit.provisioning"


class Connection:
    """Patched Bluetooth stack around setup_session."""

    def __init__(self) -> None:
        """Start with a reachable device and a working connection."""
        self.device: object | None = object()
        self.client = MagicMock()
        self.client.disconnect = AsyncMock()
        self.connect = AsyncMock(return_value=self.client)
        self.session = object()
        self.active = 0
        self.max_active = 0
        self.auth_hash: bytes | None = None

    @asynccontextmanager
    async def open_session(
        self, client: object, *, auth_hash: bytes | None = None
    ) -> AsyncIterator[object]:
        """Stand in for kasa_ble.open_session, counting concurrent sessions."""
        assert client is self.client
        self.auth_hash = auth_hash
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0)
            yield self.session
        finally:
            self.active -= 1


@pytest.fixture
def connection() -> Generator[Connection]:
    """Patch device lookup, connection and login."""
    conn = Connection()
    with (
        patch(f"{MODULE}.async_ble_device_from_address", lambda *_args, **_kw: conn.device),
        patch(f"{MODULE}.establish_connection", conn.connect),
        patch(f"{MODULE}.open_session", conn.open_session),
    ):
        yield conn


async def test_session_connects_and_disconnects(
    hass: HomeAssistant, connection: Connection
) -> None:
    """A session logs in on the connected client and always disconnects."""
    async with setup_session(hass, ADDRESS) as session:
        assert session is connection.session
    connection.client.disconnect.assert_awaited_once()


async def test_session_passes_account_secret(hass: HomeAssistant, connection: Connection) -> None:
    """A bound device's login secret reaches the Bluetooth login."""
    async with setup_session(hass, ADDRESS, auth_hash=b"s" * 32):
        pass
    assert connection.auth_hash == b"s" * 32


async def test_disconnect_errors_are_ignored(hass: HomeAssistant, connection: Connection) -> None:
    """The device dropping the link after joining Wi-Fi is not a failure."""
    connection.client.disconnect.side_effect = BleakError("already gone")
    async with setup_session(hass, ADDRESS):
        pass


async def test_unreachable_without_adapter(hass: HomeAssistant, connection: Connection) -> None:
    """No connectable adapter or proxy in range."""
    connection.device = None
    with pytest.raises(DeviceNotReachableError, match="No Bluetooth adapter"):
        async with setup_session(hass, ADDRESS):
            pass


async def test_connection_errors_are_wrapped(hass: HomeAssistant, connection: Connection) -> None:
    """Bleak errors, e.g. no free proxy slot, become DeviceNotReachableError."""
    connection.connect.side_effect = BleakError("no free connection slot")
    with pytest.raises(DeviceNotReachableError, match="no free connection slot"):
        async with setup_session(hass, ADDRESS):
            pass


async def test_sessions_with_one_device_are_serialised(
    hass: HomeAssistant, connection: Connection
) -> None:
    """Regression: two flows could connect to the same device at once."""

    async def use() -> None:
        async with setup_session(hass, ADDRESS):
            await asyncio.sleep(0.01)

    await asyncio.gather(use(), use())
    assert connection.max_active == 1


def _flow_manager(*results: dict[str, Any]) -> MagicMock:
    manager = MagicMock()
    manager.async_init = AsyncMock(
        return_value={"type": FlowResultType.FORM, "step_id": "user", "flow_id": "tp"}
    )
    manager.async_configure = AsyncMock(side_effect=list(results))
    manager.async_abort = MagicMock()
    return manager


@pytest.fixture(autouse=True)
def reachable(request: pytest.FixtureRequest) -> Generator[AsyncMock | None]:
    """Treat every host as reachable, except in the tests of that check."""
    if "wait_reachable" in request.node.name:
        yield None
        return
    with patch(f"{MODULE}._async_wait_reachable", AsyncMock(return_value=True)) as mock:
        yield mock


async def test_wait_reachable_succeeds_once_the_port_answers() -> None:
    """The handover waits until the device accepts connections."""
    writer = MagicMock()
    writer.wait_closed = AsyncMock()
    attempts = [OSError("refused"), (MagicMock(), writer)]

    async def _open(*_args: object) -> object:
        result = attempts.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    with (
        patch(f"{MODULE}.asyncio.open_connection", _open),
        patch.object(provisioning, "_REACHABLE_INTERVAL", 0),
    ):
        assert await provisioning._async_wait_reachable("192.0.2.8")
    writer.close.assert_called_once()


async def test_wait_reachable_gives_up() -> None:
    """A device that never answers is reported as unreachable."""
    with (
        patch(f"{MODULE}.asyncio.open_connection", AsyncMock(side_effect=OSError)),
        patch.object(provisioning, "_REACHABLE_TIMEOUT", 0),
    ):
        assert not await provisioning._async_wait_reachable("192.0.2.8")


async def test_handover_waits_for_reachable_device(
    hass: HomeAssistant, reachable: AsyncMock
) -> None:
    """Regression: TP-Link asked for credentials because the device was not up yet."""
    reachable.return_value = False
    manager = _flow_manager()
    with patch.object(hass.config_entries, "flow", manager):
        handover = await async_add_to_tplink(hass, "192.0.2.8")
    assert handover.outcome is Handover.FAILED
    manager.async_init.assert_not_awaited()


async def test_handover_aborts_flow_when_cancelled(hass: HomeAssistant) -> None:
    """Regression: closing the setup dialog during the handover left a hidden flow."""
    manager = _flow_manager()
    manager.async_configure = AsyncMock(side_effect=asyncio.CancelledError)
    with patch.object(hass.config_entries, "flow", manager), pytest.raises(asyncio.CancelledError):
        await async_add_to_tplink(hass, "192.0.2.8")
    manager.async_abort.assert_called_once_with("tp")


async def test_handover_aborts_flow_on_exception(hass: HomeAssistant) -> None:
    """Regression: an error inside the TP-Link flow left it open and hidden."""
    manager = _flow_manager()
    manager.async_configure = AsyncMock(side_effect=RuntimeError("tplink broke"))
    with patch.object(hass.config_entries, "flow", manager), pytest.raises(RuntimeError):
        await async_add_to_tplink(hass, "192.0.2.8")
    manager.async_abort.assert_called_once_with("tp")


async def test_session_lock_ignores_address_case(
    hass: HomeAssistant, connection: Connection
) -> None:
    """Regression: differently cased addresses got separate locks."""

    async def use(address: str) -> None:
        async with setup_session(hass, address):
            await asyncio.sleep(0.01)

    await asyncio.gather(use(ADDRESS), use(ADDRESS.lower()))
    assert connection.max_active == 1


@pytest.mark.usefixtures("connection")
async def test_sessions_are_spaced_out(hass: HomeAssistant) -> None:
    """A device rejects a login right after the previous session, so wait first."""
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def _sleep(delay: float) -> None:
        # This patches asyncio.sleep everywhere; the fake session yields with 0.
        if delay:
            sleeps.append(delay)
        await real_sleep(0)

    with (
        patch.object(provisioning, "_SESSION_GAP", 5.0),
        patch(f"{MODULE}.asyncio.sleep", _sleep),
    ):
        async with setup_session(hass, ADDRESS):
            pass
        assert sleeps == []
        async with setup_session(hass, ADDRESS):
            pass
    assert len(sleeps) == 1
    assert 4.0 < sleeps[0] <= 5.0


@pytest.fixture
def no_retry_delay() -> Generator[None]:
    """Skip the wait between handover attempts."""
    with patch.object(provisioning, "_HANDOVER_RETRY_DELAY", 0):
        yield


@pytest.mark.parametrize(
    ("result", "outcome"),
    [
        ({"type": FlowResultType.CREATE_ENTRY, "flow_id": "tp"}, Handover.ADDED),
        (
            {"type": FlowResultType.ABORT, "flow_id": "tp", "reason": "already_configured"},
            Handover.ALREADY_CONFIGURED,
        ),
        ({"type": FlowResultType.ABORT, "flow_id": "tp", "reason": "other"}, Handover.FAILED),
    ],
    ids=["added", "already_configured", "aborted"],
)
async def test_handover_terminal_results(
    hass: HomeAssistant, result: dict[str, Any], outcome: Handover
) -> None:
    """Terminal TP-Link results map to their outcome."""
    manager = _flow_manager(result)
    with patch.object(hass.config_entries, "flow", manager):
        handover = await async_add_to_tplink(hass, "192.0.2.8")
    assert handover.outcome is outcome
    manager.async_configure.assert_awaited_once_with("tp", {"host": "192.0.2.8"})
    manager.async_abort.assert_not_called()


async def test_handover_leaves_input_form_open(hass: HomeAssistant) -> None:
    """A TP-Link form asking for credentials stays open for the user."""
    manager = _flow_manager(
        {"type": FlowResultType.FORM, "flow_id": "tp", "step_id": "user_auth_confirm"}
    )
    with patch.object(hass.config_entries, "flow", manager):
        handover = await async_add_to_tplink(hass, "192.0.2.8")
    assert handover.outcome is Handover.NEEDS_INPUT
    assert handover.flow_id == "tp"
    manager.async_abort.assert_not_called()


@pytest.mark.usefixtures("no_retry_delay")
async def test_handover_retries_unreachable_device(hass: HomeAssistant) -> None:
    """A device that is not reachable yet is retried before giving up."""
    unreachable = {
        "type": FlowResultType.FORM,
        "flow_id": "tp",
        "step_id": "user",
        "errors": {"base": "cannot_connect"},
    }
    manager = _flow_manager(unreachable, {"type": FlowResultType.CREATE_ENTRY, "flow_id": "tp"})
    with patch.object(hass.config_entries, "flow", manager):
        handover = await async_add_to_tplink(hass, "192.0.2.8")
    assert handover.outcome is Handover.ADDED
    assert manager.async_configure.await_count == 2


@pytest.mark.usefixtures("no_retry_delay")
async def test_handover_gives_up_and_aborts_its_flow(hass: HomeAssistant) -> None:
    """A device that never becomes reachable fails and leaves no flow behind."""
    unreachable = {
        "type": FlowResultType.FORM,
        "flow_id": "tp",
        "step_id": "user",
        "errors": {"base": "cannot_connect"},
    }
    manager = _flow_manager(unreachable, unreachable, unreachable)
    with patch.object(hass.config_entries, "flow", manager):
        handover = await async_add_to_tplink(hass, "192.0.2.8")
    assert handover.outcome is Handover.FAILED
    manager.async_abort.assert_called_once_with("tp")


async def test_handover_unexpected_first_step(hass: HomeAssistant) -> None:
    """A TP-Link flow that does not start with the address form is aborted."""
    manager = _flow_manager()
    manager.async_init.return_value = {
        "type": FlowResultType.FORM,
        "step_id": "pick_device",
        "flow_id": "tp",
    }
    with patch.object(hass.config_entries, "flow", manager):
        handover = await async_add_to_tplink(hass, "192.0.2.8")
    assert handover.outcome is Handover.FAILED
    manager.async_configure.assert_not_awaited()
    manager.async_abort.assert_called_once_with("tp")

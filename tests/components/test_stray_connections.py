"""A stray TCP connection must not disturb a live panel session.

Anything on the network can open the listener port. A bare port check used
to flip the state to "handshaking" and leave it there, which made every
alarm entity unavailable although the panel was still connected.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
import pytest

from custom_components.dsc_neo_itv2.const import (
    CONN_STATE_CONNECTED,
    CONN_STATE_DISCONNECTED,
    CONN_STATE_FAILED,
    CONN_STATE_HANDSHAKING,
)
from custom_components.dsc_neo_itv2.coordinator import DscNeoCoordinator
from custom_components.dsc_neo_itv2.dsc_itv2.server import ITv2Server
from custom_components.dsc_neo_itv2.dsc_itv2.session import (
    Closed,
    Connected,
    ConnectionSettings,
    Failed,
)

COORDINATOR = "custom_components.dsc_neo_itv2.coordinator"
AUTH_FAILURE = "decryption failed"


class FakeConnection:
    """Connection whose events the test feeds by hand."""

    def __init__(self) -> None:
        self.peer_addr = ("192.0.2.1", 3096)
        self.is_open = True
        self.send_message = AsyncMock()
        self._queue: asyncio.Queue = asyncio.Queue()

    def feed(self, event: object) -> None:
        self._queue.put_nowait(event)

    def hang_up(self) -> None:
        self.is_open = False
        self._queue.put_nowait(None)

    async def events(self):
        while (event := await self._queue.get()) is not None:
            yield event


def _connected() -> MagicMock:
    event = MagicMock(spec=Connected)
    event.session_id = "123456789012"
    event.panel_firmware_major = 1
    event.panel_firmware_minor = 30
    return event


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
async def coord(hass: HomeAssistant):
    coordinator = DscNeoCoordinator(hass, "entry", MagicMock(), "127.0.0.1", 0)
    # The follow-up traffic is irrelevant here and would only sleep.
    coordinator._heartbeat_loop = AsyncMock()
    coordinator._initial_state_pull = AsyncMock()
    yield coordinator
    await coordinator.async_stop()


async def _open(coord: DscNeoCoordinator) -> FakeConnection:
    conn = FakeConnection()
    coord._spawn(coord._handle_connection(conn), name="test-conn")
    await _settle()
    return conn


async def _open_panel(coord: DscNeoCoordinator) -> FakeConnection:
    panel = await _open(coord)
    assert coord.connection_state == CONN_STATE_HANDSHAKING
    panel.feed(_connected())
    await _settle()
    assert coord.connection_state == CONN_STATE_CONNECTED
    return panel


async def test_stray_connection_keeps_live_session(coord) -> None:
    panel = await _open_panel(coord)

    stray = await _open(coord)
    assert coord.connection_state == CONN_STATE_CONNECTED
    stray.hang_up()
    await _settle()

    assert coord.connection_state == CONN_STATE_CONNECTED
    assert coord._active_conn is panel


@pytest.mark.parametrize("event", [Closed("bye"), Failed(AUTH_FAILURE)])
async def test_stray_terminal_event_keeps_live_session(coord, event) -> None:
    panel = await _open_panel(coord)
    with (
        patch(f"{COORDINATOR}.is_auth_failure_reason", return_value=True),
        patch(f"{COORDINATOR}.set_auth_failed_issue") as set_issue,
    ):
        stray = await _open(coord)
        stray.feed(event)
        stray.hang_up()
        await _settle()

    assert coord.connection_state == CONN_STATE_CONNECTED
    assert coord._active_conn is panel
    set_issue.assert_not_called()


async def test_hang_up_before_handshake_is_not_stuck(coord) -> None:
    stray = await _open(coord)
    assert coord.connection_state == CONN_STATE_HANDSHAKING
    stray.hang_up()
    await _settle()
    assert coord.connection_state == CONN_STATE_DISCONNECTED


async def test_failure_without_live_session_is_still_reported(coord) -> None:
    with (
        patch(f"{COORDINATOR}.is_auth_failure_reason", return_value=True),
        patch(f"{COORDINATOR}.set_auth_failed_issue") as set_issue,
    ):
        conn = await _open(coord)
        conn.feed(Failed(AUTH_FAILURE))
        conn.hang_up()
        await _settle()

    assert coord.connection_state == CONN_STATE_FAILED
    set_issue.assert_called_once()


async def test_panel_disconnect_is_still_reported(coord) -> None:
    panel = await _open_panel(coord)
    panel.hang_up()
    await _settle()
    assert coord.connection_state == CONN_STATE_DISCONNECTED
    assert coord._active_conn is None


async def test_panel_reconnect_replaces_old_session(coord) -> None:
    """After a panel reboot the old socket may linger; its end is ignored."""
    old = await _open_panel(coord)
    new = await _open(coord)
    new.feed(_connected())
    await _settle()
    assert coord._active_conn is new

    old.feed(Closed("late"))
    old.hang_up()
    await _settle()
    assert coord.connection_state == CONN_STATE_CONNECTED
    assert coord._active_conn is new


@pytest.mark.usefixtures("socket_enabled")
async def test_real_port_check_keeps_live_session(coord) -> None:
    """The reported case, over a real socket: connect, then hang up."""
    panel = await _open_panel(coord)
    states: list[str] = []
    update = coord._update_connection_state
    coord._update_connection_state = lambda s: (states.append(s), update(s))

    server = ITv2Server(ConnectionSettings(), host="127.0.0.1", port=0)
    await server.start()
    coord._server = server
    coord._spawn(coord._accept_loop(), name="test-accept")
    handled = asyncio.Event()
    handle = coord._handle_connection

    async def _handle(conn) -> None:
        await handle(conn)
        handled.set()

    coord._handle_connection = _handle
    _reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    writer.close()
    await writer.wait_closed()
    async with asyncio.timeout(5):
        await handled.wait()

    assert states == []
    assert coord.connection_state == CONN_STATE_CONNECTED
    assert coord._active_conn is panel

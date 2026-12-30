"""The server's side of receiving: a busy account, a daemon that receives by itself, and status."""

import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

import signal_mcp.client as client_mod
import signal_mcp.config as config
import signal_mcp.server as server
import signal_mcp.store as store
from signal_mcp.client import DaemonAutoReceiveError, ReceiveBusyError, SignalError
from signal_mcp.models import Message
from tests.conftest import call_tool

TOOLS = ["receive_messages", "receive_direct"]
AUTO = "The daemon receives by itself. Restart it with `signal-mcp daemon`."


@pytest.fixture(autouse=True)
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    monkeypatch.setattr(server, "_last_freshen_at", 0.0)
    monkeypatch.setattr(server, "is_service_installed", lambda: False)
    monkeypatch.setattr(server, "_watch_pids", lambda: [])
    client = client_mod.SignalClient(account="+10000000000")
    client._ensure_caches = AsyncMock()
    client._daemon_alive = AsyncMock(return_value=False)
    client.ensure_daemon = AsyncMock()
    monkeypatch.setattr(server, "_client", client)
    store.save_message(Message(id="1700000000000", sender="+49", body="waiting",
                               timestamp=datetime.fromtimestamp(1_700_000_000)))
    yield client
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


async def _call(name, arguments=None):
    return json.loads((await call_tool(name, arguments or {}))[0].text)


@pytest.mark.parametrize("tool", TOOLS)
async def test_a_busy_account_returns_the_stored_unread_messages(client, tool):
    client.receive = AsyncMock(side_effect=ReceiveBusyError("another signal-mcp process is receiving"))
    data = await _call(tool)
    assert "Nothing was received" in data["note"] and "another signal-mcp process" in data["note"]
    assert [m["body"] for m in data["messages"]] == ["waiting"]
    assert "_warning" not in data


@pytest.mark.parametrize("tool", TOOLS)
async def test_a_daemon_that_receives_by_itself_is_reported_with_the_fix(client, tool):
    client.receive = AsyncMock(side_effect=DaemonAutoReceiveError(AUTO))
    data = await _call(tool)
    assert data["_warning"] == AUTO
    assert [m["body"] for m in data["messages"]] == ["waiting"]


@pytest.mark.parametrize("failure,expected", [
    (DaemonAutoReceiveError(AUTO), AUTO),
    (SignalError("signal-cli receive failed: not registered"), "not registered"),
    (TimeoutError(), "TimeoutError"),
])
async def test_get_unread_passes_a_failed_poll_on_as_a_warning(client, failure, expected):
    client.receive = AsyncMock(side_effect=failure)
    first = await _call("get_unread")
    assert expected in first["_warning"] and "install-service" in first["_warning"]
    # the next call is inside the cooldown: no new poll, but the problem has not gone away
    second = await _call("get_unread")
    assert expected in second["_warning"]
    client.receive.assert_awaited_once()


async def test_get_unread_says_nothing_about_a_busy_account(client):
    client.receive = AsyncMock(side_effect=ReceiveBusyError("another signal-mcp process is receiving"))
    data = await _call("get_unread")
    assert data["_warning"] == server._SERVICE_WARNING


def test_receive_descriptions_match_what_receiving_does():
    described = {t.name: t.description for t in server.TOOLS if t.name in TOOLS}
    for text in described.values():
        assert "stops the daemon" not in text and "lock file" not in text
    assert "never stops or starts a daemon" in described["receive_direct"]
    assert "refused" in described["receive_direct"]


async def test_status_reports_the_receive_mode_last_seen(client):
    assert (await _call("status"))["daemon_receive_mode"] is None

    client._daemon_alive = AsyncMock(return_value=True)
    client._rpc = AsyncMock(return_value=[])
    await client.receive()
    assert (await _call("status"))["daemon_receive_mode"] == "manual"

    client._rpc = AsyncMock(side_effect=SignalError("messages are already being received"))
    with pytest.raises(DaemonAutoReceiveError):
        await client.receive()
    assert (await _call("status"))["daemon_receive_mode"] == "on-start"


def test_the_old_lock_names_are_gone():
    assert not hasattr(config, "lock_is_live") and not hasattr(config, "RECEIVE_LOCK_FILE")

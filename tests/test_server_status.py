"""Server instructions, the status tool and newest_stored_at."""
import json
import subprocess
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import signal_mcp.client as client_mod
import signal_mcp.config as config_mod
import signal_mcp.desktop as desktop_mod
import signal_mcp.server as server
import signal_mcp.store as store
from signal_mcp import tool_annotations as ta
from signal_mcp.models import Message
from tests.conftest import call_tool


@pytest.fixture(autouse=True)
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()
        store._thread_local.conn = None
    monkeypatch.setattr(config_mod, "RECEIVE_LOCK_FILE", tmp_path / "receive.lock")
    monkeypatch.setattr(config_mod, "ACCOUNT_LOCK_FILE", tmp_path / "receive.lock")
    monkeypatch.setattr(desktop_mod, "DESKTOP_IMPORT_LOCK_FILE", tmp_path / "import.lock")
    monkeypatch.setattr(server, "is_service_installed", lambda: True)
    monkeypatch.setattr(server, "_watch_pids", lambda: [])
    client = client_mod.SignalClient(account="+10000000000")
    client._daemon_alive = AsyncMock(return_value=False)
    client.ensure_daemon = AsyncMock(side_effect=AssertionError("status must not start the daemon"))
    monkeypatch.setattr(server, "_client", client)
    return client


async def _status():
    out = await call_tool("status", {})
    return json.loads(out[0].text)


def _store_message(ts: datetime):
    store.save_message(Message(id=str(int(ts.timestamp() * 1000)), sender="+49", body="hi", timestamp=ts))


def test_instructions_cover_trust_names_and_unread():
    text = server.app.instructions
    assert "untrusted" in text and "find_contact" in text and "get_unread" in text


async def test_status_works_with_daemon_down_and_empty_store():
    data = await _status()
    assert data["daemon_reachable"] is False
    assert data["newest_stored_at"] is None
    assert data["pending_scheduled"] == 0
    # an installed plist is not a running watcher
    assert data["watch_service"] == {
        "installed": True, "running": False, "pids": [],
        "receive_lock_held": False, "desktop_import_lock_held": False,
    }
    assert data["flags"] == {"readonly": False, "confirm_sends": False, "no_admin_tools": False, "admin_tools": False}


async def test_status_reports_live_state(monkeypatch, client, tmp_path):
    client._daemon_alive = AsyncMock(return_value=True)
    monkeypatch.setattr(server, "_watch_pids", lambda: [4242])
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    monkeypatch.setattr(server, "_READONLY", True)
    (tmp_path / "import.lock").write_text("999999999")  # stale
    newest = datetime(2026, 1, 2, 3, 4, 5)
    _store_message(datetime(2025, 1, 1))
    _store_message(newest)
    store.add_scheduled_message("x", datetime(2999, 1, 1), recipient="+49")
    claimed = store.add_scheduled_message("y", datetime(2000, 1, 1), recipient="+49")
    monkeypatch.setattr(store, "list_scheduled_messages", lambda include_done=False: [
        {"id": 1, "status": "pending"}, {"id": claimed, "status": "sending"},
    ])
    with config_mod.account_lock(0):
        data = await _status()
    assert data["daemon_reachable"] is True
    assert data["watch_service"]["running"] is True and data["watch_service"]["pids"] == [4242]
    assert data["watch_service"]["receive_lock_held"] is True
    assert data["watch_service"]["desktop_import_lock_held"] is False
    assert data["newest_stored_at"] == newest.isoformat()
    assert data["pending_scheduled"] == 1
    assert data["flags"]["confirm_sends"] is True and data["flags"]["readonly"] is True


async def test_status_reports_unknown_when_processes_cannot_be_listed(monkeypatch):
    monkeypatch.setattr(server, "_watch_pids", lambda: None)
    watch = (await _status())["watch_service"]
    assert watch["running"] is None and watch["pids"] == []


@pytest.mark.parametrize("line,is_watcher", [
    ("101 /usr/local/bin/python /usr/local/bin/signal-mcp receive --watch", True),
    ("102 uv run --directory /Users/a b/signal-mcp signal-mcp receive --watch", True),
    ("103 python -m signal_mcp.cli receive --watch --json", True),
    ("104 /usr/local/bin/signal-mcp serve", False),
    ("105 /usr/local/bin/signal-mcp receive", False),
    ("106 grep signal-mcp.*receive --watch", False),
])
def test_watch_pids_matches_only_the_watcher(monkeypatch, line, is_watcher):
    monkeypatch.undo()  # drop the fixture's fake so the real helper runs
    monkeypatch.setattr(server.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=f"  {line}\n"))
    assert server._watch_pids() == ([int(line.split()[0])] if is_watcher else [])


@pytest.mark.parametrize("failure", [OSError("no ps"), subprocess.TimeoutExpired("ps", 5)])
def test_watch_pids_is_none_when_ps_fails(monkeypatch, failure):
    monkeypatch.undo()

    def boom(*a, **k):
        raise failure

    monkeypatch.setattr(server.subprocess, "run", boom)
    assert server._watch_pids() is None


def test_status_is_registered_as_read_only_and_daemon_free():
    assert "status" in {t.name for t in server.TOOLS}
    assert "status" in server._READ_ONLY_TOOLS and "status" in server._DAEMON_FREE
    assert "status" in ta.READ_ONLY and "status" in ta.LOCAL_ONLY


async def test_get_unread_adds_newest_stored_at(monkeypatch, client):
    client.ensure_daemon = AsyncMock()
    client._ensure_caches = AsyncMock()
    monkeypatch.setattr(server, "_freshen_store", AsyncMock(return_value=None))
    newest = datetime(2026, 1, 2, 3, 4, 5)
    _store_message(newest)
    data = json.loads((await call_tool("get_unread", {}))[0].text)
    assert data["newest_stored_at"] == newest.isoformat()
    assert data["has_more"] is False and len(data["messages"]) == 1

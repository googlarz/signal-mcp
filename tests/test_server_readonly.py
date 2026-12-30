"""SIGNAL_MCP_READONLY: nothing stops the daemon, writes a file or marks a message read."""
import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

import signal_mcp.client as client_mod
import signal_mcp.server as server
import signal_mcp.store as store
from signal_mcp.models import Message
from tests.conftest import call_tool

THEM = "+4915100000001"


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()
        store._thread_local.conn = None
    monkeypatch.setattr(client_mod, "ATTACHMENT_DIR", tmp_path / "attachments")
    monkeypatch.setattr(server._config, "ATTACHMENT_DIR", tmp_path / "attachments")
    monkeypatch.setattr(server, "_READONLY", True)
    monkeypatch.setattr(server, "_last_freshen_at", 0.0)


@pytest.fixture
def client(monkeypatch):
    fake = client_mod.SignalClient(account="+10000000000")
    fake.ensure_daemon = AsyncMock()
    fake._ensure_caches = AsyncMock()
    fake._rpc = AsyncMock(return_value={"data": "aGVsbG8="})
    fake.receive_messages = AsyncMock(return_value=[])
    fake.receive_direct = AsyncMock(return_value=[])
    fake.stop_daemon = AsyncMock()
    monkeypatch.setattr(server, "_client", fake)
    store.save_message(Message(id="m1", sender=THEM, body="hi", timestamp=datetime(2026, 1, 1)))
    return fake


def _unread() -> list[str]:
    return [m.id for m in store.get_unread_messages()]


async def test_receive_direct_is_hidden_and_rejected(client):
    assert "receive_direct" not in {t.name for t in (await server._list_tools(None, None)).tools}
    out = await call_tool("receive_direct", {})
    assert "read-only" in out[0].text
    client.receive_direct.assert_not_awaited()
    client.stop_daemon.assert_not_awaited()


async def test_get_attachment_does_not_download(client, tmp_path):
    out = await call_tool("get_attachment", {"filename": "abc.jpg"})
    assert out[0].text.startswith("Error") and "read-only" in out[0].text
    client._rpc.assert_not_awaited()
    client.ensure_daemon.assert_not_awaited()
    assert not (tmp_path / "attachments").exists()


async def test_get_attachment_serves_a_file_that_is_there(client, tmp_path):
    (tmp_path / "attachments").mkdir()
    (tmp_path / "attachments" / "abc.jpg").write_bytes(b"jpg")
    out = await call_tool("get_attachment", {"filename": "abc.jpg"})
    assert json.loads(out[0].text)["size"] == 3
    client._rpc.assert_not_awaited()


@pytest.mark.parametrize("filename", ["../test.db", "..", ""])
async def test_get_attachment_stays_in_its_folder(client, tmp_path, filename):
    (tmp_path / "attachments").mkdir()
    out = await call_tool("get_attachment", {"filename": filename})
    assert out[0].text.startswith("Error")
    client._rpc.assert_not_awaited()


@pytest.mark.parametrize("name,arguments", [("get_conversation", {"recipient": THEM}), ("get_unread", {})])
async def test_reading_marks_nothing_read(client, name, arguments):
    out = await call_tool(name, arguments)
    assert "hi" in out[0].text
    assert _unread() == ["m1"]


@pytest.mark.parametrize("name,arguments", [("get_conversation", {"recipient": THEM}), ("get_unread", {})])
async def test_reading_marks_read_when_not_read_only(monkeypatch, client, name, arguments):
    monkeypatch.setattr(server, "_READONLY", False)
    await call_tool(name, arguments)
    assert _unread() == []


async def test_downloading_still_works_when_not_read_only(monkeypatch, client, tmp_path):
    monkeypatch.setattr(server, "_READONLY", False)
    out = await call_tool("get_attachment", {"filename": "abc.jpg"})
    assert json.loads(out[0].text)["size"] == 5
    assert (tmp_path / "attachments" / "abc.jpg").read_bytes() == b"hello"


@pytest.mark.parametrize("name", ["get_conversation", "get_unread"])
async def test_the_listing_says_that_nothing_is_marked(client, name):
    tool = next(t for t in (await server._list_tools(None, None)).tools if t.name == name)
    assert "read-only mode: nothing is marked read" in tool.description

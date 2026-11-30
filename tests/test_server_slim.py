"""Serialized messages omit null/empty fields; list_conversations and export_messages take a limit."""
import csv
import io
import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

import signal_mcp.client as client_mod
import signal_mcp.server as server
import signal_mcp.store as store
from signal_mcp.models import Attachment, Message
from tests.conftest import call_tool


@pytest.fixture(autouse=True)
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()
        store._thread_local.conn = None
    monkeypatch.setattr(client_mod, "_contact_cache", {})
    monkeypatch.setattr(client_mod, "_group_cache", {})
    client = client_mod.SignalClient(account="+10000000000")
    client.ensure_daemon = AsyncMock()
    client._ensure_caches = AsyncMock()
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_freshen_store", AsyncMock(return_value=None))
    # three conversations, oldest first
    for day, sender in enumerate(["+491", "+492", "+493"], 1):
        store.save_message(Message(
            id=f"m{day}", sender=sender, body=f"body {day}", timestamp=datetime(2026, 1, day),
            attachments=[Attachment(content_type="image/png", filename="a.png")] if day == 3 else [],
        ))
    return client


async def _json(name, arguments):
    out = await call_tool(name, arguments)
    return json.loads(out[0].text)


def _assert_slim(message):
    empty = {k: v for k, v in message.items() if v is None or v in ("", [], {})}
    assert not empty, empty


@pytest.mark.parametrize("name,arguments", [
    ("get_unread", {}),
    ("get_conversation", {"recipient": "+493"}),
    ("search_messages", {"query": "body"}),
    ("export_messages", {}),
])
async def test_messages_omit_null_and_empty_fields(name, arguments):
    data = await _json(name, arguments)
    if name == "export_messages":
        data = json.loads(data["data"])
    messages = data["messages"] if isinstance(data, dict) else data
    assert messages
    for message in messages:
        _assert_slim(message)
        assert {"id", "sender", "body", "timestamp"} <= set(message)
        assert "group_id" not in message and "reactions" not in message
        for attachment in message.get("attachments", []):
            _assert_slim(attachment)
            assert attachment["filename"] == "a.png"


async def test_slimming_keeps_false_and_zero(client):
    assert server._slim({"a": False, "b": 0, "c": None, "d": [{"e": ""}], "f": {"g": []}}) == {
        "a": False, "b": 0, "d": [{}],
    }


@pytest.mark.parametrize("name", ["receive_messages", "receive_direct"])
async def test_received_messages_are_slimmed_too(monkeypatch, client, name):
    message = Message(id="9", sender="+49", body="live", timestamp=datetime(2026, 1, 1))
    monkeypatch.setattr(client, name, AsyncMock(return_value=[message]))
    (received,) = await _json(name, {})
    _assert_slim(received)
    assert received["body"] == "live"


async def test_list_conversations_limit_keeps_the_most_recent():
    assert [c["id"] for c in await _json("list_conversations", {})] == ["+493", "+492", "+491"]
    assert [c["id"] for c in await _json("list_conversations", {"limit": 2})] == ["+493", "+492"]
    assert len(await _json("list_conversations", {"limit": 0})) == 1  # clamped, never "everything"


async def test_export_limit_keeps_the_newest_in_chronological_order():
    everything = json.loads((await _json("export_messages", {}))["data"])
    assert [m["id"] for m in everything] == ["m1", "m2", "m3"]
    limited = json.loads((await _json("export_messages", {"limit": 2}))["data"])
    assert [m["id"] for m in limited] == ["m2", "m3"]


async def test_export_csv_limit_keeps_header_and_multiline_bodies():
    store.save_message(Message(id="m4", sender="+494", body="two\nlines", timestamp=datetime(2026, 1, 4)))
    full = (await _json("export_messages", {"format": "csv"}))["data"]
    limited = (await _json("export_messages", {"format": "csv", "limit": 2}))["data"]
    rows = list(csv.reader(io.StringIO(limited)))
    assert rows[0] == list(csv.reader(io.StringIO(full)))[0]
    assert [r[0] for r in rows[1:]] == ["m3", "m4"] and rows[2][7] == "two\nlines"
    assert len(list(csv.reader(io.StringIO(full)))) == 5


def test_limit_is_declared_in_the_schemas():
    tools = {t.name: t for t in server.TOOLS}
    for name in ("list_conversations", "export_messages"):
        assert "limit" in tools[name].input_schema["properties"]

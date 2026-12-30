"""Joining a group and answering a message request ask first, receive_direct starts no daemon,
and run-scheduled reports jobs it left pending."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

import signal_mcp.client as client_mod
import signal_mcp.server as server
from signal_mcp import store
from signal_mcp.cli import cli
from tests.conftest import FakeReceiveProc, call_tool

ALICE = "+15550000001"
URI = "https://signal.group/#CjQKIabc"


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "edges.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    yield
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


@pytest.fixture
def client(monkeypatch):
    client = client_mod.SignalClient(account="+15550000000")
    monkeypatch.setattr(server, "_client", client)
    return client


@pytest.mark.parametrize("tool, arguments, method, shown", [
    ("join_group", {"uri": URI}, "join_group", URI),
    ("send_message_request_response", {"sender": ALICE, "accept": True}, "send_message_request_response", ALICE),
])
async def test_it_is_gated_with_a_preview(client, monkeypatch, tool, arguments, method, shown):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    action = AsyncMock()
    monkeypatch.setattr(client, method, action)
    monkeypatch.setattr(client, "ensure_daemon", AsyncMock())
    (reply,) = await call_tool(tool, arguments)
    assert "cannot ask you for approval" in reply.text
    action.assert_not_called()
    assert shown in "\n".join(server._send_summary(tool, arguments))


async def test_receive_direct_starts_no_daemon_and_honours_ignore_options(client, monkeypatch):
    monkeypatch.setattr(client, "ensure_daemon", AsyncMock(side_effect=AssertionError("started a daemon")))
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(client, "_ensure_caches", AsyncMock())
    spawn = AsyncMock(return_value=FakeReceiveProc())
    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", spawn)
    await call_tool("receive_direct", {"timeout": 1, "ignore_attachments": True})
    assert "--ignore-attachments" in spawn.await_args.args


def test_the_schema_states_the_real_message_limit():
    for tool in server.TOOLS:
        if tool.name in ("receive_messages", "receive_direct"):
            assert "default: 100" in tool.input_schema["properties"]["max_messages"]["description"]


@pytest.mark.parametrize("results, stays, code", [
    ([{"id": 1, "status": "pending", "error": "no daemon"}], False, 1),
    ([{"id": 1, "status": "failed", "error": "Could not be started; still pending"}], True, 1),
    ([{"id": 1, "status": "sent", "timestamp": 5}], False, 0),
    ([], False, 0),
])
def test_run_scheduled_exits_non_zero_while_due_jobs_stay_pending(results, stays, code):
    if stays:
        store.add_scheduled_message("later", datetime.now() - timedelta(minutes=1), recipient=ALICE)
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.process_scheduled_messages = AsyncMock(return_value=results)
    with patch("signal_mcp.cli.SignalClient", return_value=client):
        assert CliRunner().invoke(cli, ["run-scheduled"]).exit_code == code

"""send_attachment must send every file it was given and report which ones, so nobody has to guess."""
import json

import httpx
import pytest
import respx

import signal_mcp.config as _config_mod
import signal_mcp.server as _server_mod
import signal_mcp.store as _store_mod
from signal_mcp.client import SignalClient
from signal_mcp.config import DAEMON_URL
from tests.conftest import call_tool


def rpc_ok(result) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


@pytest.fixture(autouse=True)
def reset_client(monkeypatch, tmp_path):
    monkeypatch.setattr(_store_mod, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(_store_mod, "_initialized_paths", set())
    if getattr(_store_mod._thread_local, "conn", None) is not None:
        _store_mod._thread_local.conn.close()
        _store_mod._thread_local.conn = None
    client = SignalClient(account="+10000000000")
    monkeypatch.setattr("signal_mcp.server._client", client)

    async def noop():
        pass

    monkeypatch.setattr(client, "ensure_daemon", noop)
    return client


def _files(tmp_path):
    first, second = tmp_path / "first.pdf", tmp_path / "second.pdf"
    first.write_bytes(b"1" * 10)
    second.write_bytes(b"2" * 20)
    return first, second


def _sent(route) -> list[str]:
    return json.loads(route.calls[0].request.read())["params"]["attachment"]


@respx.mock
@pytest.mark.asyncio
async def test_path_and_paths_together_send_both_files(tmp_path):
    first, second = _files(tmp_path)
    route = respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok({"timestamp": 5})))
    result = await call_tool("send_attachment", {
        "recipient": "+19999999999", "path": str(first), "paths": [str(second)],
    })
    assert len(_sent(route)) == 2
    assert [f["name"] for f in json.loads(result[0].text)["files"]] == ["first.pdf", "second.pdf"]


@respx.mock
@pytest.mark.asyncio
async def test_result_lists_every_file_with_its_size(tmp_path):
    first, second = _files(tmp_path)
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok({"timestamp": 5})))
    result = await call_tool("send_attachment", {
        "recipient": "+19999999999", "paths": [str(first), str(second)],
    })
    data = json.loads(result[0].text)
    assert data["files"] == [{"name": "first.pdf", "bytes": 10}, {"name": "second.pdf", "bytes": 20}]


@respx.mock
@pytest.mark.asyncio
async def test_group_attachment_reports_files_too(tmp_path):
    first, second = _files(tmp_path)
    route = respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok({"timestamp": 5})))
    result = await call_tool("send_group_attachment", {
        "group_id": "grp==", "path": str(first), "paths": [str(second)],
    })
    assert len(_sent(route)) == 2
    assert len(json.loads(result[0].text)["files"]) == 2


@respx.mock
@pytest.mark.asyncio
async def test_same_file_twice_is_sent_once(tmp_path):
    first, _ = _files(tmp_path)
    route = respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok({"timestamp": 5})))
    await call_tool("send_attachment", {
        "recipient": "+19999999999", "path": str(first), "paths": [str(first)],
    })
    assert len(_sent(route)) == 1


@respx.mock
@pytest.mark.asyncio
async def test_missing_file_sends_nothing(tmp_path):
    first, _ = _files(tmp_path)
    route = respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok({"timestamp": 5})))
    result = await call_tool("send_attachment", {
        "recipient": "+19999999999", "paths": [str(first), str(tmp_path / "gone.pdf")],
    })
    assert not route.called
    assert "gone.pdf" in result[0].text


@respx.mock
@pytest.mark.asyncio
async def test_stored_message_remembers_the_files(tmp_path):
    first, second = _files(tmp_path)
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok({"timestamp": 5})))
    await call_tool("send_attachment", {
        "recipient": "+19999999999", "paths": [str(first), str(second)], "caption": "two",
    })
    row = _store_mod._connect().execute(
        "SELECT body, extras FROM messages WHERE recipient = '+19999999999'"
    ).fetchone()
    assert row[0] == "two"
    assert json.loads(row[1])["files"] == ["first.pdf", "second.pdf"]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"paths": 5}, {"paths": [1]}, {"paths": [None]}, {"path": 5}])
async def test_wrong_types_give_a_clean_error(arguments):
    route = respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok({"timestamp": 5})))
    result = await call_tool("send_attachment", {"recipient": "+19999999999", **arguments})
    assert not route.called
    assert result[0].text.startswith("Error:")

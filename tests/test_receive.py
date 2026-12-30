"""The one receive entry: daemon when it answers, else `signal-cli receive`; never stops or starts one."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import signal_mcp.client as client_mod
import signal_mcp.config as config
from signal_mcp import store
from signal_mcp.client import (
    DaemonAutoReceiveError, DaemonUnreachableError, ReceiveBusyError, SignalClient, SignalError,
)
from tests.conftest import FakeReceiveProc

OWN, ALICE = "+15550000000", "+15550000001"


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "receive.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    yield
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


@pytest.fixture
def client(monkeypatch):
    client = SignalClient(account=OWN)
    for name in ("stop_daemon", "ensure_daemon"):
        monkeypatch.setattr(client, name, AsyncMock(side_effect=AssertionError(f"receive called {name}")))
    return client


def envelope(ts, text):
    return {"envelope": {"source": ALICE, "timestamp": ts, "dataMessage": {"message": text}}}


def line(ts, text):
    return json.dumps(envelope(ts, text)).encode() + b"\n"


def direct(monkeypatch, client, **proc):
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    calls = []

    async def spawn(*argv, **kwargs):
        calls.append((argv, kwargs, config.account_lock_held()))
        return FakeReceiveProc(**proc)

    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", spawn)
    return calls


def stored():
    return sorted(m.body for m in store.get_conversation(ALICE))


async def test_without_a_daemon_signal_cli_receives_under_the_lock(client, monkeypatch):
    calls = direct(monkeypatch, client, stdout=line(1000, "one") + line(2000, "two"))
    assert [m.body for m in await client.receive(timeout=3)] == ["one", "two"]
    (argv, kwargs, locked), = calls
    assert argv[:5] == ("signal-cli", "-u", OWN, "-o", "json")
    assert argv[argv.index("--max-messages") + 1] == "100" and argv[argv.index("--timeout") + 1] == "3"
    assert kwargs["limit"] == 16 * 1024 * 1024
    assert locked and not config.account_lock_held()
    assert stored() == ["one", "two"]


async def test_the_wrappers_pass_their_limits_and_return_only_new_messages(client, monkeypatch):
    calls = direct(monkeypatch, client, stdout=line(1000, "one"))
    assert len(await client.receive_direct(timeout=1, max_messages=7, ignore_stories=True)) == 1
    assert await client.receive_messages(timeout=1) == []
    assert "--ignore-stories" in calls[0][0] and calls[0][0][calls[0][0].index("--max-messages") + 1] == "7"


async def test_what_was_read_survives_a_timeout(client, monkeypatch):
    monkeypatch.setattr(client_mod, "_RECEIVE_GRACE", 0.1)
    direct(monkeypatch, client, stdout=line(1000, "kept") + b'{"envelope": {"sou', hang=True)
    with pytest.raises(SignalError, match=r"did not finish.*1 new message"):
        await client.receive(timeout=0)
    assert stored() == ["kept"]
    assert config.FAILED_ENVELOPES_FILE.read_text().startswith('{"envelope": {"sou')
    assert not config.account_lock_held()


async def test_what_was_read_survives_a_failing_exit(client, monkeypatch):
    direct(monkeypatch, client, stdout=line(1000, "kept"), returncode=1, stderr=b"boom")
    with pytest.raises(SignalError, match=r"receive failed: boom.*1 new message"):
        await client.receive(timeout=1)
    assert stored() == ["kept"]


async def test_a_cancelled_receive_ends_signal_cli_and_keeps_what_it_printed(client, monkeypatch):
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    proc = FakeReceiveProc(stdout=line(1000, "one"), hang=True)
    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    task = asyncio.create_task(client.receive(timeout=30))
    while not stored():
        await asyncio.sleep(0.01)
    proc.stdout.feed_data(line(2000, "two"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.returncode == -9 and stored() == ["one", "two"]
    assert not config.account_lock_held()


async def test_with_a_daemon_it_is_asked_and_no_process_is_spawned(client, monkeypatch):
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=True))
    spawn = AsyncMock()
    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", spawn)

    async def rpc(method, params, timeout, restart):
        assert (method, restart, config.account_lock_held()) == ("receive", False, True)
        assert params == {"timeout": 3, "maxMessages": 100} and timeout is None
        return [envelope(1000, "one")]

    monkeypatch.setattr(client, "_rpc", rpc)
    assert [m.body for m in await client.receive(timeout=3)] == ["one"]
    spawn.assert_not_called()


async def test_a_daemon_that_receives_by_itself_is_a_typed_error(client, monkeypatch):
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=True))
    reply = MagicMock()
    reply.json.return_value = {"error": {"code": -1, "message":
                               "Receive command cannot be used if messages are already being received."}}
    monkeypatch.setattr(client._http, "post", AsyncMock(return_value=reply))
    with pytest.raises(DaemonAutoReceiveError, match="--receive-mode manual"):
        await client.receive()


async def test_a_lock_held_elsewhere_is_busy(client, monkeypatch):
    calls = direct(monkeypatch, client)
    with config.account_lock(0):
        with pytest.raises(ReceiveBusyError):
            await client.receive()
        waiting = asyncio.create_task(client.receive(wait_for_lock=10))
        await asyncio.sleep(0.1)
        assert not calls and not waiting.done()
    assert await waiting == []


async def test_an_unknown_ignore_flag_is_refused(client):
    with pytest.raises(TypeError, match="ignore_everything"):
        await client.receive(ignore_everything=True)


async def test_no_connection_is_typed_and_a_send_still_restarts(monkeypatch):
    client = SignalClient(account=OWN)
    restarts = AsyncMock()
    monkeypatch.setattr(client, "ensure_daemon", restarts)
    monkeypatch.setattr(client._http, "post", AsyncMock(side_effect=httpx.ConnectError("refused")))
    with pytest.raises(DaemonUnreachableError, match="daemon not running"):
        await client._rpc("version")
    restarts.assert_awaited_once()
    with pytest.raises(DaemonUnreachableError):
        await client._rpc("receive", restart=False)
    restarts.assert_awaited_once()

    restarts.side_effect = SignalError("signal-cli stopped while starting")
    with pytest.raises(DaemonUnreachableError, match="stopped while starting"):
        await client._rpc("version")

    monkeypatch.setattr(client._http, "post", AsyncMock(side_effect=httpx.ConnectTimeout("slow")))
    with pytest.raises(DaemonUnreachableError, match="timed out"):
        await client._rpc("send")


async def test_the_stream_stops_on_a_daemon_that_receives_by_itself(client, monkeypatch):
    monkeypatch.setattr(client, "receive", AsyncMock(side_effect=DaemonAutoReceiveError("on-start")))
    with pytest.raises(DaemonAutoReceiveError):
        async for _ in client.receive_stream(poll_interval=0):
            pass


@pytest.mark.parametrize("flag", ["ignore_attachments", "ignore_stories", "ignore_avatars", "ignore_stickers"])
async def test_an_ignore_flag_a_daemon_cannot_honour_is_refused(client, monkeypatch, flag):
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=True))
    rpc, spawn = AsyncMock(return_value=[]), AsyncMock()
    monkeypatch.setattr(client, "_rpc", rpc)
    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", spawn)
    for receive in (client.receive, client.receive_direct):
        with pytest.raises(SignalError, match=f"{flag}.*daemon is running"):
            await receive(**{flag: True})
    rpc.assert_not_called()  # nothing was taken off the server
    spawn.assert_not_called()
    assert await client.receive(**{flag: False}) == []


async def test_looking_up_names_before_a_receive_starts_no_daemon(monkeypatch):
    """The receive tools load contact and group names first; that must not start a daemon."""
    monkeypatch.setattr(client_mod, "_contact_cache_loaded", False)
    monkeypatch.setattr(client_mod, "_group_cache_loaded", False)
    monkeypatch.setattr(client_mod, "_daemon_last_ok_at", 0.0)
    client = SignalClient(account=OWN)
    start = AsyncMock(side_effect=AssertionError("started a daemon"))
    monkeypatch.setattr(client, "_start_daemon", start)
    monkeypatch.setattr(client._http, "post", AsyncMock(side_effect=httpx.ConnectError("refused")))
    await client._ensure_caches()
    assert client.resolve_name(ALICE) == ALICE
    start.assert_not_called()
    assert client_mod._contact_cache_loaded is False  # so a later call with a daemon fills it
    with pytest.raises(AssertionError, match="started a daemon"):
        await client.send_message(ALICE, "hi")  # anything that sends still starts one

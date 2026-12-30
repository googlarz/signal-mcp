"""What signal-cli has handed over is acknowledged: it must reach the store whatever happens next."""

import asyncio
import contextlib
import json
import sqlite3
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx
import pytest

import signal_mcp.client as client_mod
import signal_mcp.config as config
from signal_mcp import store
from signal_mcp.client import SignalClient, SignalError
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
def client():
    return SignalClient(account=OWN)


def envelope(ts, text):
    return {"envelope": {"source": ALICE, "timestamp": ts, "dataMessage": {"message": text}}}


def line(ts, text):
    return json.dumps(envelope(ts, text)).encode() + b"\n"


def stored():
    return sorted(m.body for m in store.get_conversation(ALICE))


def answer(*envelopes):
    response = MagicMock()
    response.json.return_value = {"result": list(envelopes)}
    return response


class Daemon:
    """A daemon whose `receive` answers only when released."""

    def __init__(self, monkeypatch, client, *envelopes):
        self.asked, self.release = asyncio.Event(), asyncio.Event()
        self.timeout = None
        self.envelopes = envelopes

        async def post(url, json, timeout):
            if json["method"] == "receive":
                self.timeout = timeout
                self.asked.set()
                await self.release.wait()
                return answer(*self.envelopes)
            return MagicMock(status_code=200)

        monkeypatch.setattr(client._http, "post", post)
        monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=True))


# ── the daemon's receive ─────────────────────────────────────────────────────

async def test_the_daemon_receive_has_no_read_timeout(client, monkeypatch):
    daemon = Daemon(monkeypatch, client)
    daemon.release.set()
    await client.receive(timeout=5)
    assert isinstance(daemon.timeout, httpx.Timeout) and daemon.timeout.read is None
    assert daemon.timeout.connect == 2.0


async def test_a_cancelled_daemon_receive_still_stores_what_the_daemon_hands_over(client, monkeypatch):
    daemon = Daemon(monkeypatch, client, envelope(1000, "one"))
    task = asyncio.create_task(client.receive(timeout=5))
    await daemon.asked.wait()
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()  # and again: it still may not be abandoned
    await asyncio.sleep(0.05)
    assert not task.done() and config.account_lock_held()
    daemon.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stored() == ["one"] and not config.account_lock_held()


async def test_an_anyio_cancel_scope_does_not_lose_the_batch_either(client, monkeypatch):
    """The MCP server cancels a request through an anyio scope, which cancels again at every await."""
    daemon = Daemon(monkeypatch, client, envelope(1000, "one"))
    async with anyio.create_task_group() as group:
        group.start_soon(client.receive)
        await daemon.asked.wait()
        group.cancel_scope.cancel()
        asyncio.get_running_loop().call_later(0.05, daemon.release.set)
    assert stored() == ["one"] and not config.account_lock_held()


async def test_a_daemon_that_stops_answering_does_not_hold_the_lock_for_ever(client, monkeypatch):
    monkeypatch.setattr(client_mod, "_RECEIVE_PING", 0.01)
    daemon = Daemon(monkeypatch, client)
    alive = [True]
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=lambda: alive.pop() if alive else False))
    with pytest.raises(SignalError, match="stopped answering"):
        await asyncio.wait_for(client.receive(timeout=5), 5)
    assert not config.account_lock_held() and daemon.asked.is_set()


async def test_a_receive_the_daemon_never_finishes_is_given_up(client, monkeypatch):
    monkeypatch.setattr(client_mod, "_RECEIVE_PING", 0.01)
    monkeypatch.setattr(client_mod, "_RECEIVE_SLACK", 0.05)
    Daemon(monkeypatch, client)  # alive, but the receive is never answered
    with pytest.raises(SignalError, match="did not finish"):
        await asyncio.wait_for(client.receive(timeout=0), 5)
    assert not config.account_lock_held()


def test_the_bound_covers_every_message_arriving_just_inside_the_quiet_time():
    assert client_mod._receive_bound(5, 100) >= 101 * 5
    assert client_mod._receive_bound(5, 10**9) <= client_mod._RECEIVE_CEILING + client_mod._RECEIVE_SLACK
    assert client_mod._receive_bound(7200, 1) >= 7200


# ── the direct receive ───────────────────────────────────────────────────────

async def test_cancelling_reads_what_an_exited_signal_cli_left_in_the_pipe(client, monkeypatch):
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    proc = FakeReceiveProc(stdout=line(1000, "one"), hang=True)
    proc.returncode = 0  # gone already, its output still unread
    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    release = asyncio.Event()
    real = client._handle_line

    def slow(text):
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(5)
        return real(text)

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(client, "_handle_line", slow)
    task = asyncio.create_task(client.receive(timeout=30))
    await asyncio.sleep(0.1)  # now storing "one"
    proc.stdout.feed_data(line(2000, "two") + line(3000, "three"))
    proc.stdout.feed_eof()
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done() and config.account_lock_held()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stored() == ["one", "three", "two"]


async def test_an_anyio_cancel_scope_still_drains_the_direct_receive(client, monkeypatch):
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    proc = FakeReceiveProc(stdout=line(1000, "one"), hang=True)
    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    async with anyio.create_task_group() as group:
        group.start_soon(client.receive)
        while not stored():
            await asyncio.sleep(0.01)
        proc.stdout.feed_data(line(2000, "two") + line(3000, "three"))
        group.cancel_scope.cancel()
    assert stored() == ["one", "three", "two"] and proc.returncode == -9


# ── a busy store, and the envelopes set aside ────────────────────────────────

def busy(monkeypatch, times):
    """save_message finds the store locked *times* times."""
    real, left = store.save_message, [times]

    def save(msg, own_number=""):
        if left[0]:
            left[0] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(msg, own_number)

    monkeypatch.setattr(store, "save_message", save)
    monkeypatch.setattr(client_mod, "_BUSY_PAUSE", 0.0)


def test_a_busy_store_is_tried_again(client, monkeypatch):
    busy(monkeypatch, 2)
    assert client._handle_envelope(envelope(1000, "one")).body == "one"
    assert stored() == ["one"] and not config.FAILED_ENVELOPES_FILE.exists()


def test_a_store_that_stays_busy_sets_the_envelope_aside(client, monkeypatch):
    busy(monkeypatch, 99)
    assert client._handle_envelope(envelope(1000, "one")) is None
    assert json.loads(config.FAILED_ENVELOPES_FILE.read_text()) == envelope(1000, "one")


def set_aside(*lines):
    config.FAILED_ENVELOPES_FILE.write_text("".join(f"{text}\n" for text in lines))


async def test_the_next_receive_stores_the_envelopes_set_aside_and_keeps_the_broken_ones(client, monkeypatch):
    set_aside(json.dumps(envelope(1000, "old")), '{"envelope": {"sou', "[1]", json.dumps(envelope(2000, "older")))
    daemon = Daemon(monkeypatch, client, envelope(3000, "new"))
    daemon.release.set()
    assert [m.body for m in await client.receive()] == ["old", "older", "new"]
    assert stored() == ["new", "old", "older"]
    assert config.FAILED_ENVELOPES_FILE.read_text() == '{"envelope": {"sou\n[1]\n'
    if config.os.name != "nt":
        assert config.FAILED_ENVELOPES_FILE.stat().st_mode & 0o777 == 0o600


async def test_a_file_that_is_fully_replayed_is_removed(client, monkeypatch):
    set_aside(json.dumps(envelope(1000, "old")))
    Daemon(monkeypatch, client).release.set()
    await client.receive()
    assert stored() == ["old"] and not config.FAILED_ENVELOPES_FILE.exists()


async def test_a_replay_that_finds_the_store_busy_keeps_the_rest(client, monkeypatch):
    lines = [json.dumps(envelope(1000, "one")), json.dumps(envelope(2000, "two"))]
    set_aside(*lines)
    busy(monkeypatch, 99)
    Daemon(monkeypatch, client).release.set()
    assert await client.receive() == []
    assert config.FAILED_ENVELOPES_FILE.read_text().splitlines() == lines


async def test_replayed_messages_reach_the_caller_when_the_receive_then_fails(client, monkeypatch):
    set_aside(json.dumps(envelope(1000, "old")))
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec",
                        AsyncMock(return_value=FakeReceiveProc(returncode=1, stderr=b"boom")))
    with pytest.raises(SignalError, match="boom") as raised:
        await client.receive()
    assert [m.body for m in raised.value.received] == ["old"]


# ── replaying while the user deletes ─────────────────────────────────────────

def test_a_delete_during_a_replay_is_not_undone_by_it(client, monkeypatch):
    client._handle_envelope(envelope(500, "stored before"))
    set_aside(json.dumps(envelope(1000, "one")), json.dumps(envelope(2000, "two")))
    real, threads = client._apply_envelope, []

    def apply(data):
        if not threads:
            threads.append(threading.Thread(target=store.clear_store))
            threads[0].start()
            threads[0].join(0.3)  # it has to wait for this line, or finishes right here
        return real(data)

    monkeypatch.setattr(client, "_apply_envelope", apply)
    client._replay_failed()
    threads[0].join(10)
    assert stored() == [] and not config.FAILED_ENVELOPES_FILE.exists()


def test_an_envelope_set_aside_during_a_replay_waits_for_it_and_is_kept(client, monkeypatch):
    set_aside(json.dumps(envelope(1000, "one")), "broken")
    real, threads = client._apply_envelope, []

    def apply(data):
        if not threads:
            threads.append(threading.Thread(target=client_mod._keep_failed_envelope,
                                            args=("added meanwhile", OSError())))
            threads[0].start()
            threads[0].join(0.3)
            assert threads[0].is_alive()
        return real(data)

    monkeypatch.setattr(client, "_apply_envelope", apply)
    assert [m.body for m in client._replay_failed()] == ["one"]
    threads[0].join(10)
    assert config.FAILED_ENVELOPES_FILE.read_text() == "broken\nadded meanwhile\n"


def test_deleting_messages_removes_a_half_written_replacement_too(client):
    client._handle_envelope(envelope(500, "stored"))
    part = config.FAILED_ENVELOPES_FILE.with_name(config.FAILED_ENVELOPES_FILE.name + ".x1y2.tmp")
    part.write_text("secret")
    store.clear_store()
    assert not part.exists()


@pytest.mark.parametrize("delete", [lambda: store.delete_conversation_messages(ALICE, OWN),
                                    lambda: store.prune_old_messages(days=30)], ids=["conversation", "prune"])
def test_a_delete_that_removes_rows_drops_only_the_set_aside_envelopes_it_covers(client, delete):
    client._handle_envelope(envelope(500, "stored"))
    recent = envelope(int(time.time() * 1000), "other")
    recent["envelope"]["source"] = "+15550000002"
    set_aside(json.dumps(envelope(1000, "covered")), json.dumps(recent))
    assert delete() == 1
    assert config.FAILED_ENVELOPES_FILE.read_text() == json.dumps(recent) + "\n"


def cut(ts, **extra):
    """A set-aside line cut off inside the message text."""
    envelope_ = {"source": "+15550000002", "timestamp": ts, **extra, "dataMessage": {"message": "secret text"}}
    return json.dumps({"envelope": envelope_})[:-8]


@pytest.mark.parametrize("rows", [True, False], ids=["with-rows", "no-rows"])
def test_a_conversation_delete_drops_cut_off_lines_unless_they_name_another_group(client, rows):
    if rows:
        client._handle_envelope(envelope(500, "stored"))
    other_group = '{"envelope": {"dataMessage": {"groupInfo": {"groupId": "b3RoZXI="}, "message": "sec'
    set_aside(cut(1000), '{"envelope": {"sou', other_group)
    store.delete_conversation_messages(ALICE, OWN)
    assert config.FAILED_ENVELOPES_FILE.read_text() == other_group + "\n"


@pytest.mark.parametrize("rows", [True, False], ids=["with-rows", "no-rows"])
def test_a_prune_drops_cut_off_lines_that_are_old_or_undated(client, rows):
    if rows:
        client._handle_envelope(envelope(500, "stored"))
    recent = cut(int(time.time() * 1000))
    set_aside(cut(1000), '{"envelope": {"sou', recent)
    store.prune_old_messages(days=30)
    assert config.FAILED_ENVELOPES_FILE.read_text() == recent + "\n"


async def test_the_lock_is_kept_until_a_cancelled_replay_has_ended(client, monkeypatch):
    set_aside(json.dumps(envelope(1000, "one")))
    Daemon(monkeypatch, client).release.set()
    started, release = threading.Event(), threading.Event()
    real = client._apply_envelope

    def apply(data):
        started.set()
        release.wait(5)
        return real(data)

    monkeypatch.setattr(client, "_apply_envelope", apply)
    task = asyncio.create_task(client.receive())
    while not started.is_set():
        await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done() and config.account_lock_held()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stored() == ["one"] and not config.account_lock_held()


# ── what was set aside does not override what came after it ──────────────────

def remote_delete(target):
    return {"envelope": {"source": ALICE, "timestamp": target + 500,
                         "dataMessage": {"remoteDelete": {"targetTimestamp": target}}}}


def edit(target, at, text):
    return {"envelope": {"source": ALICE, "timestamp": at, "editMessage": {
        "targetSentTimestamp": target, "dataMessage": {"timestamp": at, "message": text}}}}


def sideline(monkeypatch, client, data):
    with monkeypatch.context() as patch:
        patch.setattr(client, "_apply_envelope", MagicMock(side_effect=OSError("disk")))
        client._handle_envelope(data)


def only_message():
    (message,) = store.get_conversation(ALICE)
    return message


def test_a_message_deleted_while_set_aside_comes_back_marked_deleted(client, monkeypatch):
    sideline(monkeypatch, client, envelope(1000, "one"))
    client._handle_envelope(remote_delete(1000))
    client._replay_failed()
    assert only_message().extras.get("remote_deleted") is True


def test_an_older_edit_set_aside_does_not_undo_a_newer_one(client, monkeypatch):
    client._handle_envelope(envelope(1000, "v0"))
    sideline(monkeypatch, client, edit(1000, 2000, "v1"))
    client._handle_envelope(edit(1000, 3000, "v2"))
    client._replay_failed()
    assert only_message().body == "v2"
    assert not config.FAILED_ENVELOPES_FILE.exists()


@pytest.mark.parametrize("set_aside_too", [[], [edit(1000, 2000, "v1")]], ids=["original", "and-an-older-edit"])
def test_an_original_set_aside_does_not_undo_a_later_edit(client, monkeypatch, set_aside_too):
    for data in [envelope(1000, "v0"), *set_aside_too]:
        sideline(monkeypatch, client, data)
    client._handle_envelope(edit(1000, 3000, "v2"))
    client._replay_failed()
    assert only_message().body == "v2"


def test_a_delete_waits_with_its_message_while_that_cannot_be_processed(client, monkeypatch):
    sideline(monkeypatch, client, envelope(1000, "one"))
    client._handle_envelope(remote_delete(1000))
    with monkeypatch.context() as patch:
        real = client._apply_envelope
        patch.setattr(client, "_apply_envelope",
                      lambda data: real(data) if "remoteDelete" in data["envelope"]["dataMessage"] else 1 / 0)
        client._replay_failed()
    client._replay_failed()
    assert only_message().extras.get("remote_deleted") is True
    assert not config.FAILED_ENVELOPES_FILE.exists()


def test_a_delete_of_a_message_that_is_not_set_aside_is_not_kept(client, monkeypatch):
    sideline(monkeypatch, client, envelope(1000, "one"))
    client._handle_envelope(envelope(7000, "other"))
    client._handle_envelope(remote_delete(7000))
    assert len(config.FAILED_ENVELOPES_FILE.read_text().splitlines()) == 1


def by(sender, data):
    data["envelope"]["source"] = sender
    return data


@pytest.mark.parametrize("later", [
    remote_delete(100),  # its digits are part of the set-aside message's timestamp
    by("+15550000009", remote_delete(1000)),  # another author's message of that millisecond
    edit(100, 3000, "v2"),
], ids=["part-of-a-number", "another-author", "edit"])
def test_a_later_change_of_another_message_is_not_set_aside(client, monkeypatch, later):
    sideline(monkeypatch, client, envelope(1000, "one"))
    client._handle_envelope(later)
    assert len(config.FAILED_ENVELOPES_FILE.read_text().splitlines()) == 1


def test_a_delete_under_the_authors_other_name_is_set_aside(client, monkeypatch):
    message, delete = envelope(1000, "one"), remote_delete(1000)
    message["envelope"] |= {"sourceUuid": "0d5a1f2e-1111-4222-8333-944455556666"}
    delete["envelope"] |= {"source": "0d5a1f2e-1111-4222-8333-944455556666"}
    sideline(monkeypatch, client, message)
    client._handle_envelope(delete)
    assert len(config.FAILED_ENVELOPES_FILE.read_text().splitlines()) == 2


@pytest.mark.parametrize("cut, kept", [
    ('{"envelope": {"source": "%s", "timestamp": 1000, "data' % ALICE, 2),
    ('{"envelope": {"source": "%s", "timestamp": 10000, "data' % ALICE, 1),
    ('{"envelope": {"source": "+15550000009", "timestamp": 1000, "data', 1),
], ids=["same", "longer-number", "other-sender"])
def test_a_cut_off_line_counts_only_with_the_whole_number_and_the_sender(client, cut, kept):
    set_aside(cut)
    client._handle_envelope(remote_delete(1000))
    assert len(config.FAILED_ENVELOPES_FILE.read_text().splitlines()) == kept


# ── the RPC permit is free while the daemon is recovered ─────────────────────

async def test_no_rpc_permit_is_held_while_the_daemon_is_restarted(client, monkeypatch):
    client._rpc_sem = asyncio.Semaphore(1)
    held = []

    async def ensure(force=False):
        held.append(client._rpc_sem.locked())

    monkeypatch.setattr(client, "ensure_daemon", ensure)
    response = MagicMock()
    response.json.return_value = {"result": {}}
    monkeypatch.setattr(client._http, "post", AsyncMock(side_effect=[httpx.ConnectError("no"), response]))
    assert await client._rpc("version") == {}
    assert held == [False] and not client._rpc_sem.locked()

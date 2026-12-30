"""Scheduled messages: id filter, one-sender claim, dead claims, and the watch auto-send."""

import sqlite3
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from click.testing import CliRunner

import signal_mcp.client as client_mod
import signal_mcp.store as _store_mod
from signal_mcp.cli import cli
from signal_mcp.client import DaemonUnreachableError, SignalClient, SignalError
from signal_mcp.models import SendResult


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(_store_mod, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(_store_mod, "_initialized_paths", set())
    monkeypatch.delenv("SIGNAL_MCP_CONFIRM_SENDS", raising=False)
    monkeypatch.delenv("SIGNAL_MCP_SEND_SCHEDULED", raising=False)
    if getattr(_store_mod._thread_local, "conn", None) is not None:
        _store_mod._thread_local.conn.close()
        _store_mod._thread_local.conn = None


@pytest.fixture
def client(monkeypatch):
    c = SignalClient(account="+10000000000")
    monkeypatch.setattr(c, "ensure_daemon", AsyncMock(side_effect=AssertionError("the scheduler starts no daemon")))
    monkeypatch.setattr(c, "_daemon_alive", AsyncMock(return_value=True))
    monkeypatch.setattr(c, "send_message", AsyncMock(
        return_value=SendResult(timestamp=111, recipient="+15555555555", success=True)))
    return c


def _due(message="hi", recipient="+15555555555"):
    return _store_mod.add_scheduled_message(
        message, datetime.now() - timedelta(minutes=1), recipient=recipient)


def _row(job_id):
    return {r["id"]: r for r in _store_mod.list_scheduled_messages(include_done=True)}[job_id]


def _age_claim(job_id, seconds):
    with _store_mod._db() as conn:
        conn.execute("UPDATE scheduled_messages SET claimed_at = ? WHERE id = ?",
                     (int(time.time()) - seconds, job_id))


# ── ids filter ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ids_limits_the_run_to_those_due_jobs(client):
    first, second = _due("one"), _due("two")
    future = _store_mod.add_scheduled_message(
        "later", datetime.now() + timedelta(days=1), recipient="+15555555555")

    results = await client.process_scheduled_messages(ids=[second, future, 9999])

    assert [r["id"] for r in results] == [second]
    client.send_message.assert_awaited_once_with("+15555555555", "two")
    assert _row(first)["status"] == "pending"
    assert _row(future)["status"] == "pending"


@pytest.mark.asyncio
async def test_empty_ids_sends_nothing(client):
    job = _due()

    assert await client.process_scheduled_messages(ids=[]) == []

    client.send_message.assert_not_awaited()
    assert _row(job)["status"] == "pending"


# ── claim ─────────────────────────────────────────────────────────────────────

def test_claim_succeeds_only_once_even_across_connections():
    job = _due()
    assert _store_mod.claim_scheduled_message(job) is True
    assert _store_mod.claim_scheduled_message(job) is False
    # a second process has its own connection to the same file
    other = sqlite3.connect(str(_store_mod.DB_PATH))
    try:
        cur = other.execute("UPDATE scheduled_messages SET status = 'sending' "
                            "WHERE id = ? AND status = 'pending'", (job,))
        assert cur.rowcount == 0
    finally:
        other.close()
    assert _row(job)["status"] == "sending"
    assert _store_mod.get_pending_scheduled() == []
    assert _store_mod.cancel_scheduled_message(job) is False


def test_cancelled_job_cannot_be_claimed():
    job = _due()
    _store_mod.cancel_scheduled_message(job)
    assert _store_mod.claim_scheduled_message(job) is False


@pytest.mark.asyncio
async def test_job_claimed_elsewhere_after_listing_is_not_sent(client, monkeypatch):
    job = _due()
    listed = _store_mod.get_pending_scheduled()
    assert _store_mod.claim_scheduled_message(job)  # the other process wins
    monkeypatch.setattr(_store_mod, "get_pending_scheduled", lambda now=None: listed)

    assert await client.process_scheduled_messages() == []

    client.send_message.assert_not_awaited()
    assert _row(job)["status"] == "sending"


@pytest.mark.asyncio
async def test_job_is_claimed_while_it_is_being_sent(client):
    job = _due()
    seen = []

    async def send(recipient, message):
        seen.append(_row(job)["status"])
        return SendResult(timestamp=1, recipient=recipient, success=True)

    client.send_message.side_effect = send
    await client.process_scheduled_messages()

    assert seen == ["sending"]
    assert _row(job)["status"] == "sent"


@pytest.mark.asyncio
async def test_dead_claim_is_marked_failed_and_never_resent(client):
    job = _due()
    _store_mod.claim_scheduled_message(job)
    _age_claim(job, 3600)

    results = await client.process_scheduled_messages()

    client.send_message.assert_not_awaited()
    assert results == [{"id": job, "status": "failed", "error": _row(job)["error"]}]
    assert _row(job)["status"] == "failed"
    assert "may have been sent" in _row(job)["error"]
    assert await client.process_scheduled_messages() == []


@pytest.mark.asyncio
async def test_recent_claim_is_left_alone(client):
    job = _due()
    _store_mod.claim_scheduled_message(job)

    assert await client.process_scheduled_messages() == []

    assert _row(job)["status"] == "sending"
    # still visible in the default listing, so it does not silently disappear
    assert [r["id"] for r in _store_mod.list_scheduled_messages()] == [job]


def test_late_success_overrides_a_dead_claim_verdict():
    job = _due()
    _store_mod.claim_scheduled_message(job)
    _age_claim(job, 3600)
    assert [r["id"] for r in _store_mod.fail_stale_scheduled_claims()] == [job]

    _store_mod.mark_scheduled_sent(job)

    assert _row(job)["status"] == "sent" and _row(job)["error"] is None


def test_existing_database_gains_the_claim_column(tmp_path):
    old = sqlite3.connect(str(_store_mod.DB_PATH))
    old.execute(
        "CREATE TABLE scheduled_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, recipient TEXT,"
        " group_id TEXT, message TEXT NOT NULL, send_at TEXT NOT NULL,"
        " created_at TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', error TEXT)")
    old.execute("INSERT INTO scheduled_messages (recipient, message, send_at)"
                " VALUES ('+15555555555', 'old', '2020-01-01T00:00:00')")
    old.commit()
    old.close()

    assert _store_mod.claim_scheduled_message(1) is True


# ── receive --watch auto-send ─────────────────────────────────────────────────

def _watch_client(**overrides):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client._daemon_alive = AsyncMock(return_value=True)
    client.process_scheduled_messages = AsyncMock(return_value=[])
    client.settle_scheduled_claims = SignalClient(account="+10000000000").settle_scheduled_claims  # the real sweep
    for key, value in overrides.items():
        setattr(client, key, value)
    return client


def _run_watch(client, cycles, seconds_per_cycle=30.0, desktop=False, args=(),
               opt_in=("--send-scheduled",)):
    """Run `receive --watch` for *cycles* receive polls on a fake clock."""
    calls = [0]
    clock = [1000.0]

    def _poll():
        calls[0] += 1
        if calls[0] > cycles:
            raise KeyboardInterrupt()

    async def _receive(**kwargs):
        _poll()
        return []

    def _sync():
        _poll()
        return {"imported": 0}

    async def _sleep(_):
        clock[0] += seconds_per_cycle

    client.receive_direct = _receive
    fake_time = MagicMock()
    fake_time.monotonic = lambda: clock[0]
    with patch("signal_mcp.cli.SignalClient", return_value=client), \
         patch("signal_mcp.cli.time", fake_time), \
         patch("signal_mcp.desktop.SIGNAL_DB") as mock_db, \
         patch("signal_mcp.desktop.sync_from_desktop", side_effect=_sync), \
         patch("asyncio.sleep", side_effect=_sleep):
        mock_db.exists.return_value = desktop
        result = CliRunner().invoke(cli, ["receive", "--watch", *opt_in, *args])
    assert result.exit_code == 0, result.output
    return result


@pytest.mark.parametrize("desktop", [True, False])
def test_watch_sends_nothing_by_default(desktop):
    job = _due()
    dead = _due("stuck")
    _store_mod.claim_scheduled_message(dead)
    _age_claim(dead, 3600)
    client = _watch_client()

    _run_watch(client, cycles=3, seconds_per_cycle=100.0, desktop=desktop, opt_in=())

    client.process_scheduled_messages.assert_not_awaited()
    client._daemon_alive.assert_not_awaited()
    assert _row(job)["status"] == "pending"
    assert _row(dead)["status"] == "sending"  # the scheduler is not run at all


@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_watch_sending_can_be_enabled_by_environment(monkeypatch, value):
    monkeypatch.setenv("SIGNAL_MCP_SEND_SCHEDULED", value)
    _due()
    client = _watch_client()

    _run_watch(client, cycles=1, opt_in=())

    client.process_scheduled_messages.assert_awaited_once()


@pytest.mark.parametrize("value", ["", "0", "false"])
def test_watch_stays_off_for_a_falsy_environment_value(monkeypatch, value):
    monkeypatch.setenv("SIGNAL_MCP_SEND_SCHEDULED", value)
    _due()
    client = _watch_client()

    _run_watch(client, cycles=1, opt_in=())

    client.process_scheduled_messages.assert_not_awaited()


def test_send_scheduled_without_watch_is_rejected():
    client = _watch_client()

    with patch("signal_mcp.cli.SignalClient", return_value=client):
        result = CliRunner().invoke(cli, ["receive", "--send-scheduled"])

    assert result.exit_code == 2
    assert "--watch" in result.output
    client.process_scheduled_messages.assert_not_awaited()


@pytest.mark.parametrize("desktop", [True, False])
def test_watch_sends_due_messages_about_once_a_minute(desktop):
    job = _due()
    client = _watch_client(process_scheduled_messages=AsyncMock(
        return_value=[{"id": job, "status": "sent", "timestamp": 5}]))

    result = _run_watch(client, cycles=5, seconds_per_cycle=30.0, desktop=desktop)

    # cycles at t=0, 30, 60, 90, 120 -> runs at 0, 60, 120
    assert client.process_scheduled_messages.await_count == 3
    assert f"sent scheduled message id={job}" in result.output


def test_watch_does_not_touch_the_daemon_when_nothing_is_due():
    client = _watch_client()

    _run_watch(client, cycles=3, seconds_per_cycle=100.0)

    client._daemon_alive.assert_not_awaited()
    client.process_scheduled_messages.assert_not_awaited()


def test_watch_leaves_jobs_pending_when_the_daemon_is_unreachable():
    job = _due()
    client = _watch_client(_daemon_alive=AsyncMock(return_value=False))

    result = _run_watch(client, cycles=3, seconds_per_cycle=100.0)

    client.process_scheduled_messages.assert_not_awaited()
    client.ensure_daemon.assert_not_called()
    assert _row(job)["status"] == "pending"
    assert result.output.count("daemon is not reachable") == 1  # not once a minute


@pytest.mark.parametrize("opt_in", ["flag", "env"])
@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_watch_never_auto_sends_when_sends_need_confirmation(monkeypatch, value, opt_in):
    monkeypatch.setenv("SIGNAL_MCP_CONFIRM_SENDS", value)
    if opt_in == "env":
        monkeypatch.setenv("SIGNAL_MCP_SEND_SCHEDULED", "1")
    job = _due()
    client = _watch_client()

    result = _run_watch(client, cycles=3, seconds_per_cycle=100.0,
                        opt_in=("--send-scheduled",) if opt_in == "flag" else ())

    client.process_scheduled_messages.assert_not_awaited()
    assert _row(job)["status"] == "pending"
    assert result.output.count("SIGNAL_MCP_CONFIRM_SENDS") == 1


@pytest.mark.parametrize("value", ["", "0", "false"])
def test_watch_auto_sends_when_confirmation_is_off(monkeypatch, value):
    monkeypatch.setenv("SIGNAL_MCP_CONFIRM_SENDS", value)
    _due()
    client = _watch_client()

    _run_watch(client, cycles=1)

    client.process_scheduled_messages.assert_awaited_once()


def test_watch_survives_a_scheduler_failure():
    _due()
    client = _watch_client(process_scheduled_messages=AsyncMock(
        side_effect=[SignalError("database is locked"), [], []]))

    result = _run_watch(client, cycles=3, seconds_per_cycle=60.0)

    assert client.process_scheduled_messages.await_count == 3
    assert "scheduled send error: database is locked" in result.output


def test_watch_reports_failed_jobs_and_dead_claims():
    dead = _due("stuck")
    _store_mod.claim_scheduled_message(dead)
    _age_claim(dead, 3600)
    bad = _due("bad")
    client = _watch_client(process_scheduled_messages=AsyncMock(
        return_value=[{"id": bad, "status": "failed", "error": "unregistered"}]))

    result = _run_watch(client, cycles=1)

    assert _row(dead)["status"] == "failed"
    assert f"scheduled message id={dead} failed" in result.output
    assert f"scheduled message id={bad} failed: unregistered" in result.output


def test_watch_json_output_stays_machine_readable():
    job = _due()
    client = _watch_client(process_scheduled_messages=AsyncMock(
        return_value=[{"id": job, "status": "sent", "timestamp": 5}]))

    result = _run_watch(client, cycles=1, args=["--json"])

    client.process_scheduled_messages.assert_awaited_once()
    assert result.output.strip() == ""


# ── install-service ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("system", ["Darwin", "Linux"])
@pytest.mark.parametrize("args,expected", [([], False), (["--send-scheduled"], True)])
def test_install_service_passes_send_scheduled_only_when_asked(
        tmp_path, monkeypatch, system, args, expected):
    import signal_mcp.cli as cli_mod

    plist, unit = tmp_path / "watch.plist", tmp_path / "watch.service"
    monkeypatch.setattr(cli_mod, "PLIST_PATH", plist)
    monkeypatch.setattr(cli_mod, "SYSTEMD_SERVICE_PATH", unit)
    monkeypatch.setattr(cli_mod.Path, "home", lambda: tmp_path)
    with patch("platform.system", return_value=system), \
         patch("shutil.which", return_value="/opt/bin/tool"), \
         patch("signal_mcp.cli.subprocess.run", return_value=MagicMock(returncode=0)):
        result = CliRunner().invoke(cli, ["install-service", *args])

    assert result.exit_code == 0, result.output
    written = (plist if system == "Darwin" else unit).read_text()
    assert "--watch" in written
    assert ("--send-scheduled" in written) is expected


# ── an unreachable daemon is not a failed message ────────────────────────────

async def test_due_jobs_stay_pending_while_the_daemon_is_unreachable(client):
    first, second = _due("a"), _due("b")
    client._daemon_alive.return_value = False
    results = await client.process_scheduled_messages()
    assert [(r["id"], r["status"]) for r in results] == [(first, "pending"), (second, "pending")]
    assert all("not reachable" in r["error"] for r in results)
    assert _row(first)["status"] == _row(second)["status"] == "pending"
    client.send_message.assert_not_called()

    client._daemon_alive.return_value = True
    assert [r["status"] for r in await client.process_scheduled_messages()] == ["sent", "sent"]


async def test_a_daemon_that_goes_away_after_the_claim_releases_the_job(client):
    first, second = _due("a"), _due("b")
    client.send_message.side_effect = DaemonUnreachableError("signal-cli daemon not running")
    results = await client.process_scheduled_messages()
    assert [r["status"] for r in results] == ["pending", "pending"]
    client.send_message.assert_awaited_once()  # no point in trying the next one
    assert _row(first)["status"] == _row(second)["status"] == "pending"
    assert _row(first)["claimed_at"] is None


async def test_a_connection_that_breaks_mid_send_still_fails_for_good(client):
    job = _due()
    client.send_message.side_effect = SignalError("The connection to signal-cli broke during 'send'")
    assert [r["status"] for r in await client.process_scheduled_messages()] == ["failed"]
    assert _row(job)["status"] == "failed"


async def test_a_real_send_with_nothing_listening_starts_no_daemon(monkeypatch):
    client = SignalClient(account="+10000000000")
    monkeypatch.setattr(client_mod, "_daemon_last_ok_at", 0.0)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=True))  # gone right after the check
    start = AsyncMock()
    monkeypatch.setattr(client, "_start_daemon", start)
    monkeypatch.setattr(client._http, "post", AsyncMock(side_effect=httpx.ConnectError("refused")))
    job = _due()
    assert [r["status"] for r in await client.process_scheduled_messages()] == ["pending"]
    assert _row(job)["status"] == "pending"
    start.assert_not_called()


def test_only_a_claimed_job_can_be_released():
    job = _due()
    _store_mod.claim_scheduled_message(job)
    _store_mod.mark_scheduled_sent(job)
    _store_mod.release_scheduled_claim(job)
    assert _row(job)["status"] == "sent"


def test_run_scheduled_says_pending_not_failed():
    job = _due()
    result = CliRunner().invoke(cli, ["run-scheduled"])  # conftest: nothing listens on the daemon port
    assert result.exit_code == 1 and f"Pending id={job}" in result.output and "Failed" not in result.output

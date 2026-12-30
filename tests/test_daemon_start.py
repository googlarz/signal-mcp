"""Starting the daemon: a cold JVM signal-cli can take longer than 10 seconds, a daemon another
process has just started must be waited for rather than ended, and a signal-cli that exits while
starting is reported at once with its exit code, its stderr kept in an owner-only file."""
import asyncio
import io
import os
import stat
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

import signal_mcp.client as client_mod
import signal_mcp.config as config
from signal_mcp import cli as cli_mod
from signal_mcp.client import SignalClient, SignalError


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(client_mod, "_daemon_last_ok_at", 0.0)
    monkeypatch.setattr(client_mod, "_last_failed_start", None)
    return SignalClient(account="+10000000000")


real_kill = os.kill


@pytest.fixture(autouse=True)
def no_real_kill(monkeypatch):
    """The pids here are made up, and could belong to a real process on the machine running the tests."""
    kill = MagicMock()
    monkeypatch.setattr(client_mod.os, "kill", kill)
    return kill


def alive_after(client, monkeypatch, calls):
    answers = iter([False] * calls + [True] * 1000)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=lambda: next(answers)))


def run_as_signal_cli(monkeypatch, script):
    """Start `script` where the daemon would start signal-cli. conftest refuses any program named
    signal-cli, so the stand-in has its own name."""
    guarded = client_mod.subprocess.Popen
    monkeypatch.setattr(client_mod.subprocess, "Popen", lambda argv, **kw: guarded([str(script), *argv[1:]], **kw))


def running_proc(pid=99999):
    proc = MagicMock(pid=pid)
    proc.poll.return_value = None
    proc.stderr = None
    return proc


@pytest.mark.asyncio
async def test_a_start_slower_than_ten_seconds_succeeds(client, monkeypatch):
    alive_after(client, monkeypatch, 2 + 40)  # 2 checks before the start, then 40 polls of 0.5 s = 20 s
    monkeypatch.setattr(client_mod.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    with patch("signal_mcp.client.subprocess.Popen", return_value=running_proc()):
        await client.ensure_daemon()


class FakeClock:
    """The start window on simulated time: sleep and every daemon check advance it."""

    def __init__(self, monkeypatch, check_seconds=0.0):
        self.now = 1000.0
        self.check_seconds = check_seconds
        monkeypatch.setattr(client_mod, "_clock", lambda: self.now)

        async def sleep(seconds):
            self.now += seconds
        monkeypatch.setattr(client_mod.asyncio, "sleep", sleep)


@pytest.mark.asyncio
async def test_the_window_is_time_not_a_count_of_looks(client, monkeypatch):
    """A daemon check can take 3 s (a port that accepts but never answers); the window still
    ends at 45 s of simulated time, not after 90 looks."""
    clock = FakeClock(monkeypatch)
    started = clock.now

    async def slow_check():
        clock.now += 3.0
        return False
    monkeypatch.setattr(client, "_daemon_alive", slow_check)
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    with patch("signal_mcp.client.subprocess.Popen", return_value=running_proc()):
        with pytest.raises(SignalError, match="did not answer within 45 seconds; the next call will end it"):
            await client.ensure_daemon()
    assert clock.now - started < 45 + 3 + 3 + 1  # the window, plus the checks before the start


@pytest.mark.asyncio
async def test_a_daemon_that_replaces_the_one_being_waited_for_is_waited_for_too(client, monkeypatch):
    """The recorded daemon dies and another process starts a new one: no second start."""
    FakeClock(monkeypatch)
    config.DAEMON_PID_FILE.write_text("4242")
    live = {4242}
    calls = {"n": 0}

    async def alive():
        calls["n"] += 1
        if calls["n"] == 4:  # the first daemon dies; another process records its own
            live.discard(4242)
            live.add(5353)
            config.DAEMON_PID_FILE.write_text("5353")
        return calls["n"] >= 8
    monkeypatch.setattr(client, "_daemon_alive", alive)
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: pid in live)
    popen = MagicMock()
    with patch("signal_mcp.client.subprocess.Popen", popen):
        await client.ensure_daemon()
    popen.assert_not_called()
    assert config.DAEMON_PID_FILE.read_text() == "5353"


@pytest.mark.asyncio
async def test_a_daemon_that_came_up_during_the_pace_is_used(client, monkeypatch):
    clock = FakeClock(monkeypatch)
    monkeypatch.setattr(client_mod, "_last_failed_start", clock.now)
    up = {"yes": False}
    real_sleep = client_mod.asyncio.sleep

    async def sleep(seconds):
        await real_sleep(seconds)
        up["yes"] = True  # another process's daemon answers by the end of the pace
    monkeypatch.setattr(client_mod.asyncio, "sleep", sleep)
    checks = iter([False, False])
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=lambda: next(checks, None) if not up["yes"] else True))
    popen = MagicMock()
    with patch("signal_mcp.client.subprocess.Popen", popen):
        await client.ensure_daemon()
    popen.assert_not_called()


@pytest.mark.asyncio
async def test_a_start_that_loses_to_another_waits_for_the_winner(client, monkeypatch):
    """Ours exits because another process's daemon got there first: not a failure, and the
    winner's pid file stays."""
    FakeClock(monkeypatch)
    proc = running_proc(pid=99999)
    proc.poll.return_value = 1
    proc.returncode = 1
    calls = {"n": 0}

    async def alive():
        calls["n"] += 1
        if calls["n"] == 3:  # after our start: the winner records itself
            config.DAEMON_PID_FILE.write_text("5353")
        return calls["n"] >= 5
    monkeypatch.setattr(client, "_daemon_alive", alive)
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: pid == 5353)
    with patch("signal_mcp.client.subprocess.Popen", return_value=proc):
        await client.ensure_daemon()
    assert config.DAEMON_PID_FILE.read_text() == "5353"
    assert client_mod._last_failed_start is None


def losing_start(monkeypatch, winner_pid=None):
    """Our signal-cli exits with 1 at once. With winner_pid, another process records its daemon just
    before we record ours, so our pid is the last one saved."""
    proc = running_proc(pid=99999)
    proc.poll.return_value = 1
    proc.returncode = 1

    def popen(*a, **k):
        if winner_pid:
            config.DAEMON_PID_FILE.write_text(str(winner_pid))
        return proc
    monkeypatch.setattr(client_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: pid == winner_pid)


@pytest.mark.asyncio
@pytest.mark.parametrize("winner_pid", [5353])
async def test_a_loser_that_saved_its_pid_last_still_waits_for_the_winner(client, monkeypatch, winner_pid):
    clock = FakeClock(monkeypatch)
    comes_up_at = clock.now + 30
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=lambda: clock.now >= comes_up_at))
    losing_start(monkeypatch, winner_pid)
    await client.ensure_daemon()
    assert client_mod._last_failed_start is None
    # the winner's record is put back, and never ours, which is dead
    assert client_mod.read_daemon_pid() == winner_pid


@pytest.mark.asyncio
async def test_a_failed_start_is_raised_when_the_window_ends(client, monkeypatch):
    clock = FakeClock(monkeypatch)
    began = clock.now
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    losing_start(monkeypatch)
    with pytest.raises(SignalError, match="exit code 1"):
        await client.ensure_daemon()
    assert 5 <= clock.now - began <= 6  # nobody else is starting one: no point in the full window
    assert not config.DAEMON_PID_FILE.exists()


@pytest.mark.asyncio
async def test_waiting_for_a_hung_daemon_leaves_ours_its_whole_window(client, monkeypatch, no_real_kill):
    clock = FakeClock(monkeypatch)
    config.DAEMON_PID_FILE.write_text("4242")  # fresh, signal-cli, and it never answers
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: pid == 4242)
    started = []

    def popen(*a, **k):
        started.append(clock.now)
        return running_proc()
    monkeypatch.setattr(client_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=lambda: bool(started) and clock.now >= started[0] + 40))
    await client.ensure_daemon()
    assert no_real_kill.call_args[0][0] == 4242


@pytest.mark.asyncio
async def test_the_record_is_kept_when_the_lookup_fails(client, monkeypatch, no_real_kill):
    """Not knowing what the recorded pid is must not lose track of it while it may be the daemon."""
    FakeClock(monkeypatch)
    config.DAEMON_PID_FILE.write_text("4242")
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    losing_start(monkeypatch)
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: None)
    with pytest.raises(SignalError):
        await client.ensure_daemon()
    no_real_kill.assert_not_called()
    assert config.DAEMON_PID_FILE.read_text() == "4242"


@pytest.mark.asyncio
async def test_a_fresh_pid_file_of_another_program_is_not_waited_for(client, monkeypatch):
    FakeClock(monkeypatch)
    config.DAEMON_PID_FILE.write_text("4242")  # fresh, but 4242 is not signal-cli
    checks = {"n": 0}

    async def alive():
        checks["n"] += 1
        return checks["n"] >= 4
    monkeypatch.setattr(client, "_daemon_alive", alive)
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: False)
    popen = MagicMock(return_value=running_proc())
    with patch("signal_mcp.client.subprocess.Popen", popen):
        await client.ensure_daemon()
    popen.assert_called_once()
    assert checks["n"] == 4  # no wait on 4242: the checks before the start, then one poll


@pytest.mark.asyncio
async def test_a_failed_start_is_recorded_and_a_good_one_clears_it(client, monkeypatch, tmp_path):
    fake = tmp_path / "fake-cli.sh"
    fake.write_text("#!/bin/sh\nexit 3\n")
    fake.chmod(0o755)
    run_as_signal_cli(monkeypatch, fake)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    monkeypatch.setattr(client_mod, "_DAEMON_START_WINDOW", 1.0)
    with pytest.raises(SignalError, match="exit code 3"):
        await client.ensure_daemon()
    assert client_mod._last_failed_start is not None

    FakeClock(monkeypatch)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=[False, False, True]))
    monkeypatch.setattr(client_mod.subprocess, "Popen", MagicMock(return_value=running_proc()))
    await client.ensure_daemon()
    assert client_mod._last_failed_start is None


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
def test_a_write_error_never_stops_the_draining(monkeypatch):
    """A full disk ends what is kept, not the reading: a daemon writing more than a pipe holds
    must not block."""
    import subprocess
    import threading
    monkeypatch.setattr(config, "DAEMON_ERR_FILE", client_mod.Path("/dev/full"))
    writer = subprocess.Popen(["sh", "-c", "head -c 3000000 /dev/zero >&2"], stderr=subprocess.PIPE)
    t = threading.Thread(target=client_mod._keep_errors, args=(writer.stderr,), daemon=True)
    t.start()
    assert writer.wait(timeout=10) == 0
    t.join(timeout=5)
    assert not t.is_alive()


@pytest.mark.asyncio
async def test_a_daemon_another_process_just_started_is_waited_for(client, monkeypatch):
    config.DAEMON_PID_FILE.write_text("4242")  # written just now
    alive_after(client, monkeypatch, 2 + 5)
    monkeypatch.setattr(client_mod.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: True)
    kill, popen = MagicMock(), MagicMock()
    monkeypatch.setattr(client_mod.os, "kill", kill)
    with patch("signal_mcp.client.subprocess.Popen", popen):
        await client.ensure_daemon()
    kill.assert_not_called()
    popen.assert_not_called()


@pytest.mark.asyncio
async def test_an_old_daemon_that_does_not_answer_is_replaced(client, monkeypatch):
    config.DAEMON_PID_FILE.write_text("4242")
    old = time.time() - 3600
    os.utime(config.DAEMON_PID_FILE, (old, old))
    alive_after(client, monkeypatch, 2 + 1)
    monkeypatch.setattr(client_mod.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: pid == 4242)
    kill = MagicMock()
    monkeypatch.setattr(client_mod.os, "kill", kill)
    popen = MagicMock(return_value=running_proc())
    with patch("signal_mcp.client.subprocess.Popen", popen):
        await client.ensure_daemon()
    assert kill.call_args[0][0] == 4242
    popen.assert_called_once()


@pytest.mark.asyncio
async def test_an_exit_while_starting_is_said_at_once_and_raised_when_nobody_else_came_up(client, monkeypatch, tmp_path, capsys):
    # A real process standing in for signal-cli: it writes to stderr and exits 127.
    fake = tmp_path / "fake-cli.sh"
    fake.write_text("#!/bin/sh\necho 'java.exe not found for +15550001111' >&2\nexit 127\n")
    fake.chmod(0o755)
    run_as_signal_cli(monkeypatch, fake)
    config.DAEMON_ERR_FILE.write_text("old")
    config.DAEMON_ERR_FILE.chmod(0o644)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(client_mod, "_DAEMON_START_WINDOW", 2.0)
    start = asyncio.create_task(client.ensure_daemon())
    await asyncio.sleep(1.5)
    said = capsys.readouterr().err
    assert "exit code 127" in said and "+15550001111" not in said
    assert not start.done()  # another process's daemon may still come up
    with pytest.raises(SignalError) as e:
        await start
    assert "127" in str(e.value) and str(config.DAEMON_ERR_FILE) in str(e.value)
    assert "+15550001111" not in str(e.value)
    kept = config.DAEMON_ERR_FILE.read_text()
    assert "+15550001111" in kept and "old" not in kept
    if os.name != "nt":
        assert stat.S_IMODE(config.DAEMON_ERR_FILE.stat().st_mode) == 0o600
    assert not config.DAEMON_PID_FILE.exists()


@pytest.mark.asyncio
async def test_the_kept_stderr_is_capped_and_never_blocks_the_daemon(client, monkeypatch, tmp_path):
    up = tmp_path / "up"
    fake = tmp_path / "fake-cli.sh"
    fake.write_text(f"#!/bin/sh\nhead -c 3000000 /dev/zero >&2\ntouch '{up}'\nexec sleep 30\n")
    fake.chmod(0o755)
    run_as_signal_cli(monkeypatch, fake)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=lambda: up.exists()))
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    await client.ensure_daemon()
    real_kill(int(config.DAEMON_PID_FILE.read_text()), 9)
    assert 0 < config.DAEMON_ERR_FILE.stat().st_size <= client_mod._DAEMON_ERR_CAP


@pytest.mark.asyncio
async def test_a_failed_start_paces_the_next_one(client, monkeypatch):
    monkeypatch.setattr(client_mod, "_last_failed_start", time.monotonic())
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=[False, False, True]))
    slept = []

    async def sleep(s):
        slept.append(s)
    monkeypatch.setattr(client_mod.asyncio, "sleep", sleep)
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    with patch("signal_mcp.client.subprocess.Popen", return_value=running_proc()):
        await client.ensure_daemon()
    assert slept and slept[0] > 5


# ── receive mode, the short window for a lost start, a closed stderr ─────────

def test_daemons_started_here_receive_only_on_request():
    args = client_mod.daemon_args("+10000000000", 7583)
    assert args[args.index("--receive-mode") + 1] == "manual"
    assert client_mod._is_signal_cli_args(args)
    assert client_mod.daemon_args("+1", 1, "on-start")[-2:] == ["--receive-mode", "on-start"]


@pytest.mark.asyncio
async def test_ensure_daemon_starts_in_manual_mode(client, monkeypatch):
    alive_after(client, monkeypatch, 3)
    FakeClock(monkeypatch)
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    with patch("signal_mcp.client.subprocess.Popen", return_value=running_proc()) as popen:
        await client.ensure_daemon()
    assert popen.call_args.args[0] == client_mod.daemon_args(client.account, client_mod.DAEMON_PORT)


@pytest.mark.asyncio
async def test_queued_callers_fail_quickly_when_no_other_daemon_exists(client, monkeypatch):
    clock = FakeClock(monkeypatch)
    began = clock.now
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    losing_start(monkeypatch)
    failed_at = []

    async def call():
        with pytest.raises(SignalError, match="exit code 1"):
            await client.ensure_daemon()
        failed_at.append(clock.now - began)

    await asyncio.gather(call(), call(), call())
    assert 5 <= failed_at[0] <= 6
    assert failed_at[2] <= 3 * 6 + 2 * client_mod._DAEMON_RETRY_PACE


@pytest.mark.asyncio
async def test_a_closed_stderr_does_not_stop_the_start(client, monkeypatch):
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(client_mod.sys, "stderr", closed)
    alive_after(client, monkeypatch, 3)
    FakeClock(monkeypatch)
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    with patch("signal_mcp.client.subprocess.Popen", return_value=running_proc()) as popen:
        await client.ensure_daemon()
    popen.assert_called_once()


@pytest.mark.parametrize("option, mode", [([], "manual"), (["--receive-mode", "on-start"], "on-start")])
def test_the_daemon_command_passes_the_receive_mode_and_holds_the_lock(monkeypatch, option, mode):
    started = {}

    def popen(argv, **kwargs):
        started["argv"], started["locked"] = argv, config.account_lock_held()
        proc = running_proc()
        proc.poll.return_value = 0  # ends at once
        return proc

    monkeypatch.setattr(cli_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(cli_mod, "detect_account", lambda: "+10000000000")
    monkeypatch.setattr(cli_mod.signal, "signal", lambda *a: None)
    result = CliRunner().invoke(cli_mod.cli, ["daemon", *option])
    assert result.exit_code == 0, result.output
    assert started["argv"] == client_mod.daemon_args("+10000000000", client_mod.DAEMON_PORT, mode)
    assert started["locked"] is True and not config.account_lock_held()


def test_the_daemon_command_gives_up_when_the_account_is_busy(monkeypatch):
    popen = MagicMock()
    monkeypatch.setattr(cli_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(cli_mod, "detect_account", lambda: "+10000000000")
    monkeypatch.setattr(cli_mod, "_LOCK_WAIT", 0.2)
    with config.account_lock(0):
        result = CliRunner().invoke(cli_mod.cli, ["daemon"])
    assert result.exit_code == 1 and "another signal-mcp process" in result.output
    popen.assert_not_called()

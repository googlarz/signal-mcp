"""One interprocess lock for daemon start/stop and receiving."""

import asyncio
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import signal_mcp.client as client_mod
import signal_mcp.config as config
from signal_mcp.client import SignalClient, SignalError

_HOLDER = """
import sys, time
from pathlib import Path
from signal_mcp import config
config.ACCOUNT_LOCK_FILE = Path(sys.argv[1])
with config.account_lock(10):
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""


def hold_elsewhere(seconds=30.0):
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(config.ACCOUNT_LOCK_FILE), str(seconds)],
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    return proc


@pytest.fixture
def holder():
    started = []

    def start(seconds=30.0):
        started.append(hold_elsewhere(seconds))
        return started[-1]

    yield start
    for proc in started:
        proc.kill()
        proc.wait()


def test_one_holder_at_a_time_and_a_killed_holder_releases(holder):
    proc = holder()
    assert config.account_lock_held() is True
    with pytest.raises(config.LockBusy):
        with config.account_lock(0.2):
            pass
    assert config.ACCOUNT_LOCK_FILE.read_text() == str(proc.pid)  # for diagnosis; a probe keeps it
    proc.kill()
    proc.wait()
    assert config.account_lock_held() is False
    with config.account_lock(5):
        assert config.ACCOUNT_LOCK_FILE.read_text() == str(os.getpid())
    assert config.ACCOUNT_LOCK_FILE.exists()  # never unlinked: that would let two processes hold it


def test_waiting_gets_the_lock_once_it_is_free(holder):
    holder(0.3)
    started = time.monotonic()
    with config.account_lock(10):
        assert time.monotonic() - started >= 0.2


def test_the_lock_excludes_within_one_process_too():
    with config.account_lock(0):
        assert config.account_lock_held() is True
        with pytest.raises(config.LockBusy):
            with config.account_lock(0):
                pass
    assert config.account_lock_held() is False


def test_windows_branch_locks_a_byte_past_the_pid(monkeypatch):
    calls = []
    msvcrt = MagicMock(LK_NBLCK=2, LK_UNLCK=0)
    msvcrt.locking.side_effect = lambda fd, mode, n: calls.append((mode, os.lseek(fd, 0, os.SEEK_CUR), n))
    monkeypatch.setitem(sys.modules, "msvcrt", msvcrt)
    monkeypatch.setattr(config, "_WINDOWS", True)
    with config.account_lock(0):
        pass
    assert calls == [(2, config._LOCK_BYTE, 1), (0, config._LOCK_BYTE, 1)]

    msvcrt.locking.side_effect = PermissionError(13, "locked elsewhere")
    assert config.account_lock_held() is True


def test_no_pid_liveness_probe_is_left():
    for path in Path(config.__file__).parent.glob("*.py"):
        assert not re.search(r"os\.kill\([^)]*,\s*0\)", path.read_text()), path.name


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(client_mod, "_daemon_last_ok_at", 0.0)
    monkeypatch.setattr(client_mod, "_last_failed_start", None)
    return SignalClient(account="+15550000000")


async def test_a_daemon_start_waits_for_the_lock_then_gives_up(client, holder, monkeypatch):
    holder()
    popen = MagicMock()
    monkeypatch.setattr(client_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(client_mod, "_LOCK_WAIT", 0.3)
    with pytest.raises(SignalError, match="another signal-mcp process"):
        await client.ensure_daemon()
    with pytest.raises(SignalError, match="another signal-mcp process"):
        await client.stop_daemon()
    popen.assert_not_called()


async def test_a_waiting_start_returns_when_the_daemon_comes_up(client, holder, monkeypatch):
    holder()
    popen = MagicMock()
    monkeypatch.setattr(client_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=[False, False, True]))
    await client.ensure_daemon()
    popen.assert_not_called()


async def test_a_cancelled_wait_leaves_the_lock_free(client, monkeypatch):
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    with config.account_lock(0):
        task = asyncio.create_task(client.ensure_daemon())
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert config.account_lock_held() is False

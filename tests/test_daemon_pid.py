"""The recorded daemon pid outlives a reboot: by then it may be gone (Windows raises OSError with
winerror 87, or 5, never ProcessLookupError) or belong to another program. Neither may block a start,
and only a signal-cli daemon may ever be ended."""
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import signal_mcp.client as client_mod
from signal_mcp.client import SignalClient


@pytest.fixture
def client():
    return SignalClient(account="+10000000000")


def ps_says(monkeypatch, out: str, windows: bool = False, returncode: int = 0, err: str = ""):
    monkeypatch.setattr(client_mod, "_WINDOWS", windows)
    monkeypatch.setattr(client_mod, "_PROC", client_mod.Path("/nonexistent-proc"))  # use ps
    monkeypatch.setattr(client_mod.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout=out.encode(), stderr=err.encode(), returncode=returncode))


@pytest.mark.parametrize("out, windows, expected", [
    ("/home/u/.local/bin/signal-cli -u +1 daemon --http localhost:7583", False, True),
    ("/bin/sh /opt/signal-cli/bin/signal-cli -u +1 daemon --http localhost:7583", False, True),
    ("java -classpath /opt/lib org.asamk.signal.Main -u +1 daemon", False, True),
    ("sleep 300", False, False),
    ("vim signal-cli", False, False),  # names signal-cli, but is no daemon
    ('"signal-cli.exe","4242","Console","1","9,000 K"', True, True),
    ('"notepad.exe","4242","Console","1","9,000 K"', True, False),
    ("INFO: No tasks are running which match the specified criteria.", True, False),
])
def test_is_signal_cli_daemon(monkeypatch, out, windows, expected):
    ps_says(monkeypatch, out, windows)
    assert client_mod._is_signal_cli_daemon(4242) is expected


@pytest.mark.parametrize("windows, returncode, out, err, expected", [
    (False, 1, "", "", False),  # how ps says "no such process"
    (False, 0, "", "", None),
    (False, 1, "", "ps: unrecognized option: p", None),  # BusyBox
    (False, 2, "", "", None),
    (True, 0, "", "INFO: No tasks are running which match the specified criteria.", False),
    (True, 0, "", "", None),
    (True, 1, "", "ERROR: Access denied", None),
])
def test_a_lookup_that_failed_is_not_a_no(monkeypatch, windows, returncode, out, err, expected):
    ps_says(monkeypatch, out, windows, returncode, err)
    assert client_mod._is_signal_cli_daemon(4242) is expected


def test_is_signal_cli_daemon_when_the_lookup_fails(monkeypatch):
    """No ps (a slim container, or BusyBox without -p): we cannot tell, which is not "no"."""
    monkeypatch.setattr(client_mod, "_PROC", client_mod.Path("/nonexistent-proc"))

    def boom(*a, **k):
        raise OSError("no ps")
    monkeypatch.setattr(client_mod.subprocess, "run", boom)
    assert client_mod._is_signal_cli_daemon(4242) is None


def test_the_lookup_asks_about_the_pid_it_was_given(monkeypatch):
    asked = []
    for windows in (False, True):
        monkeypatch.setattr(client_mod, "_WINDOWS", windows)
        monkeypatch.setattr(client_mod, "_PROC", client_mod.Path("/nonexistent-proc"))
        monkeypatch.setattr(client_mod.subprocess, "run",
                            lambda cmd, **k: asked.append(cmd) or SimpleNamespace(stdout=b"", stderr=b"", returncode=0))
        client_mod._is_signal_cli_daemon(4242)
    assert asked[0][:4] == ["ps", "-ww", "-p", "4242"]
    assert asked[1][:3] == ["tasklist", "/FI", "PID eq 4242"]


@pytest.mark.skipif(not client_mod.Path("/proc/self").is_dir(), reason="needs /proc")
def test_a_real_process_is_read_from_proc():
    daemon = subprocess.Popen(["bash", "-c", 'exec -a signal-cli python3 -c "import time; time.sleep(30)" '
                                              '-u +10000000000 daemon --http localhost:7583'])
    other = subprocess.Popen(["python3", "-c", "import time; time.sleep(30)", "signal-cli"])
    try:
        import time as _t
        _t.sleep(0.3)
        assert client_mod._is_signal_cli_daemon(daemon.pid) is True
        assert client_mod._is_signal_cli_daemon(other.pid) is False
    finally:
        daemon.kill()
        other.kill()
        daemon.wait()
        other.wait()
    assert client_mod._is_signal_cli_daemon(daemon.pid) is False  # gone


@pytest.mark.asyncio
async def test_stop_keeps_the_pid_file_when_it_cannot_tell(client, monkeypatch):
    cleared = []
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: 55555)
    monkeypatch.setattr(client_mod, "clear_daemon_pid", lambda: cleared.append(True))
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: None)
    kill = MagicMock()
    monkeypatch.setattr(client_mod.os, "kill", kill)
    assert await client.stop_daemon() is False
    kill.assert_not_called()
    assert not cleared


def windows_kill_error(winerror):
    def kill(pid, sig):
        raise OSError(22 if winerror == 87 else 13, "", None, winerror)
    return kill


def start_mocks(client, monkeypatch, pid):
    monkeypatch.setattr(client_mod, "_daemon_last_ok_at", 0.0)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=[False, False, True]))
    monkeypatch.setattr(client_mod.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: pid)
    cleared = []
    monkeypatch.setattr(client_mod, "clear_daemon_pid", lambda: cleared.append(True))
    monkeypatch.setattr(client_mod, "save_daemon_pid", lambda p: None)
    return cleared


@pytest.mark.asyncio
@pytest.mark.parametrize("winerror", [87, 5])
async def test_a_windows_kill_error_does_not_block_the_start(client, monkeypatch, winerror):
    cleared = start_mocks(client, monkeypatch, 55555)
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: True)
    monkeypatch.setattr(client_mod.os, "kill", windows_kill_error(winerror))
    popen = MagicMock(return_value=MagicMock(pid=99999))
    with patch("signal_mcp.client.subprocess.Popen", popen):
        await client.ensure_daemon()
    popen.assert_called_once()
    assert cleared


@pytest.mark.asyncio
async def test_a_recycled_pid_is_not_ended_and_the_daemon_starts(client, monkeypatch):
    cleared = start_mocks(client, monkeypatch, 55555)
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: False)
    kill = MagicMock()
    monkeypatch.setattr(client_mod.os, "kill", kill)
    popen = MagicMock(return_value=MagicMock(pid=99999))
    with patch("signal_mcp.client.subprocess.Popen", popen):
        await client.ensure_daemon()
    kill.assert_not_called()
    popen.assert_called_once()
    assert cleared


@pytest.mark.asyncio
async def test_stop_leaves_a_recycled_pid_alone(client, monkeypatch):
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: 55555)
    monkeypatch.setattr(client_mod, "clear_daemon_pid", lambda: None)
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: False)
    kill = MagicMock()
    monkeypatch.setattr(client_mod.os, "kill", kill)
    # lsof names a process that holds the port but is not a signal-cli daemon
    monkeypatch.setattr(client_mod.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout="777\n", returncode=0))
    assert await client.stop_daemon() is False
    kill.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("winerror", [87, 5])
async def test_stop_clears_the_pid_after_a_windows_kill_error(client, monkeypatch, winerror):
    cleared = []
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: 55555)
    monkeypatch.setattr(client_mod, "clear_daemon_pid", lambda: cleared.append(True))
    monkeypatch.setattr(client_mod, "_is_signal_cli_daemon", lambda pid: pid == 55555)
    monkeypatch.setattr(client_mod.os, "kill", windows_kill_error(winerror))
    monkeypatch.setattr(client_mod.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout="", returncode=0))
    assert await client.stop_daemon() is False
    assert cleared

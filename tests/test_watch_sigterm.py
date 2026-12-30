"""`receive --watch` stopped by SIGTERM (launchd, systemd): what was handed over still gets stored."""

import asyncio
import os
import signal
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

import signal_mcp.cli as cli_mod
import signal_mcp.desktop as _desktop

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM handlers on Windows")


@pytest.fixture(autouse=True)
def no_desktop(tmp_path, monkeypatch):
    monkeypatch.setattr(_desktop, "SIGNAL_DB", tmp_path / "absent")


@pytest.fixture(autouse=True)
def survive_sigterm():
    """A watcher without a handler must fail the test, not kill the test run."""
    previous = signal.signal(signal.SIGTERM, lambda *_: None)
    yield
    signal.signal(signal.SIGTERM, previous)


def terminate():
    os.kill(os.getpid(), signal.SIGTERM)


def watch(receive, *args):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.receive_direct = receive
    with patch.object(cli_mod, "SignalClient", return_value=client):
        return CliRunner().invoke(cli_mod.cli, ["receive", "--watch", *args])


def test_the_receive_in_flight_finishes_and_no_other_starts():
    calls, stored = [], []

    async def receive(timeout):
        calls.append(timeout)
        if len(calls) > 1:
            raise KeyboardInterrupt  # still watching after SIGTERM
        terminate()
        await asyncio.sleep(0.05)
        stored.append("handed over")
        return []

    result = watch(receive, "--interval", "0")
    assert result.exit_code == 0, result.output
    assert len(calls) == 1 and stored == ["handed over"]


def test_a_watcher_waiting_for_the_next_cycle_stops_at_once():
    async def receive(timeout):
        asyncio.get_running_loop().call_later(0.05, terminate)
        asyncio.get_running_loop().call_later(5, signal.raise_signal, signal.SIGINT)  # backstop
        return []

    start = os.times().elapsed
    result = watch(receive, "--interval", "30")
    assert result.exit_code == 0, result.output
    assert os.times().elapsed - start < 3


def test_a_receive_that_does_not_end_is_given_up_after_the_grace_time(monkeypatch):
    monkeypatch.setattr(cli_mod, "_WATCH_STOP_GRACE", 0.1, raising=False)
    calls = []

    async def receive(timeout):
        calls.append(timeout)
        if len(calls) > 1:
            raise KeyboardInterrupt
        terminate()
        await asyncio.sleep(5)
        raise KeyboardInterrupt  # nothing gave it up

    start = os.times().elapsed
    result = watch(receive, "--interval", "0")
    assert result.exit_code == 0, result.output
    assert len(calls) == 1 and os.times().elapsed - start < 3

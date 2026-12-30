"""Shared test helpers."""
import socket
from pathlib import Path

import pytest
from mcp.types import CallToolRequestParams
from signal_mcp.server import call_tool as _call_tool, get_client, TOOLS  # re-export for tests
from signal_mcp.config import DAEMON_PORT


@pytest.fixture(autouse=True)
def block_live_daemon(monkeypatch):
    """Refuse connections to the daemon port, so a test never reaches a real signal-cli."""
    for name in ("connect", "connect_ex"):
        real = getattr(socket.socket, name)

        def guarded(sock, address, _real=real):
            if isinstance(address, tuple) and address[1:2] == (DAEMON_PORT,):
                raise ConnectionRefusedError("tests must not reach the real daemon")
            return _real(sock, address)

        monkeypatch.setattr(socket.socket, name, guarded)


@pytest.fixture(autouse=True)
def widen_send_roots(monkeypatch, tmp_path_factory):
    """Tests across this suite use throwaway paths -- literal "/tmp/..." or
    pytest's own tmp_path -- as stand-ins for attachment/avatar/sticker-pack
    paths; none of them are actually read from disk by the code under test
    (the RPC call itself is always mocked), so widen the SIGNAL_MCP_SEND_ROOTS
    allowlist (see config.validate_send_path) to cover both for the whole
    suite rather than rewriting every test's fixture path."""
    import signal_mcp.config as _config_mod
    monkeypatch.setattr(_config_mod, "SEND_ROOTS", [
        *_config_mod.SEND_ROOTS, Path("/tmp"), tmp_path_factory.getbasetemp(),
    ])


@pytest.fixture(autouse=True)
def isolate_live_service_state(monkeypatch, tmp_path_factory):
    """The suite must never touch the developer's running signal-mcp.

    An unmocked daemon test once started a real signal-cli and its cleanup deleted the live
    ~/.local/share/signal-mcp/daemon.pid. Point every state file at a temp dir and make signal-cli
    look absent, as it is on CI; tests that need either patch it themselves, as before."""
    import asyncio
    import subprocess

    import signal_mcp.client as _client
    import signal_mcp.config as _config
    import signal_mcp.desktop as _desktop
    import signal_mcp.mac_dialog as _mac_dialog

    state = tmp_path_factory.mktemp("signal-mcp-state")
    monkeypatch.setattr(_config, "STATE_DIR", state)
    monkeypatch.setattr(_config, "DAEMON_PID_FILE", state / "daemon.pid")
    monkeypatch.setattr(_config, "DAEMON_ERR_FILE", state / "daemon.err")
    monkeypatch.setattr(_config, "WEBHOOK_CONFIG_FILE", state / "webhook.json")
    monkeypatch.setattr(_config, "STAGING_DIR", state / "staging")
    monkeypatch.setattr(_config, "FAILED_ENVELOPES_FILE", state / "failed-envelopes.jsonl")
    monkeypatch.setattr(_config, "ACCOUNT_LOCK_FILE", state / "account.lock")
    monkeypatch.setattr(_config, "RECEIVE_LOCK_FILE", state / "account.lock")
    monkeypatch.setattr(_desktop, "DESKTOP_IMPORT_LOCK_FILE", state / "desktop-import.lock")
    # a developer machine runs the background service; CI does not. Test as CI does.
    monkeypatch.setattr(_config, "is_service_installed", lambda: False)
    monkeypatch.setattr(_client, "is_service_installed", lambda: False)

    # no approval dialog on a developer's screen: behave like CI (not a Mac); dialog tests opt in
    # with a fake process
    monkeypatch.setattr(_mac_dialog, "PLATFORM", "linux")

    real_popen, real_exec = subprocess.Popen, asyncio.create_subprocess_exec

    def _no_real_programs(real):
        def guarded(*args, **kwargs):
            first = args[0] if args else None
            argv = first if isinstance(first, (list, tuple)) else args
            program = str(argv[0]) if argv else ""
            # same outcome as a machine without the program (CI); never start the real one
            for blocked in ("signal-cli", "osascript"):
                if program.endswith(blocked):
                    raise FileNotFoundError(2, f"{blocked} is not available in tests", blocked)
            return real(*args, **kwargs)
        return guarded

    monkeypatch.setattr(subprocess, "Popen", _no_real_programs(real_popen))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_real_programs(real_exec))


class FakeReceiveProc:
    """A `signal-cli receive` process: prints *stdout* and exits, or stays running with hang=True."""

    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0, hang: bool = False):
        import asyncio
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()
        if not hang:
            self.stdout.feed_eof()
        self.returncode, self._exit, self.pid = None, returncode, 4242

    async def wait(self):
        if self.returncode is None:
            self.returncode = self._exit
        return self.returncode

    def kill(self):
        self.returncode = -9
        self.stdout.feed_eof()


async def call_tool(name: str, arguments: dict):
    """Thin shim so existing tests keep their (name, args) call signature."""
    return (await _call_tool(None, CallToolRequestParams(name=name, arguments=arguments))).content

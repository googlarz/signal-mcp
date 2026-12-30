"""`receive --watch`: both legs, only new messages out, quiet output, and doctor next to a watcher."""

import plistlib
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

import signal_mcp.cli as cli_mod
import signal_mcp.store as store
from signal_mcp import desktop
from signal_mcp.cli import cli
from signal_mcp.config import set_webhook_url
from signal_mcp.client import DaemonAutoReceiveError, ReceiveBusyError, SignalCliNotFoundError, SignalError
from signal_mcp.models import Message

OWN, ALICE = "+15550000000", "+15550000001"
HOOK = "http://127.0.0.1:9/hook"


def _msg(body="hi", ts=1_700_000_000_000, sender=ALICE):
    return Message(id=str(ts), sender=sender, body=body, timestamp=datetime.fromtimestamp(ts / 1000))


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    monkeypatch.delenv("SIGNAL_MCP_WEBHOOK", raising=False)
    yield
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


class Watch:
    """Run `receive --watch` for *cycles* cycles on a fake clock that advances *step* seconds a cycle."""

    def __init__(self, sync=None, receive=None, *, alive=False, desktop_present=True):
        self.cycle, self.now = 0, 1000.0
        self.synced_at, self.received_at = [], []
        self.sync, self.receive, self.desktop_present = sync, receive, desktop_present
        self.post = AsyncMock()
        self.client = MagicMock()
        self.client.__aenter__ = AsyncMock(return_value=self.client)
        self.client.__aexit__ = AsyncMock(return_value=False)
        self.client._daemon_alive = AsyncMock(return_value=alive)
        self.client.receive_direct = self._receive

    async def _receive(self, **kwargs):
        self.received_at.append(self.cycle)
        return self.receive(self.cycle) if self.receive else []

    def _sync(self, progress_cb=None, signal_dir=None, inserted=None):
        self.synced_at.append(self.cycle)
        new, incremental = self.sync(self.cycle) if self.sync else ([], True)
        inserted.extend(new)
        return {"imported": len(new), "incremental": incremental}

    def run(self, cycles, *args, step=1.0):
        async def _sleep(_):
            self.cycle += 1
            self.now += step
            if self.cycle >= cycles:
                raise KeyboardInterrupt()

        with patch("signal_mcp.cli.SignalClient", return_value=self.client), \
             patch("signal_mcp.desktop.SIGNAL_DB") as db, \
             patch("signal_mcp.desktop.db_fingerprint", side_effect=lambda: (self.cycle,)), \
             patch("signal_mcp.desktop.sync_from_desktop", side_effect=self._sync), \
             patch("signal_mcp.webhook.post_webhook_batch", self.post), \
             patch("signal_mcp.cli.time.monotonic", side_effect=lambda: self.now), \
             patch("asyncio.sleep", side_effect=_sleep):
            db.exists.return_value = self.desktop_present
            self.result = CliRunner().invoke(cli, ["receive", "--watch", *args])
        return self.result


def _posted(watch):
    return [[m.body for m in call.args[1]] for call in watch.post.await_args_list]


# ── Desktop errors back off and recover ──────────────────────────────────────

def test_desktop_error_is_retried_with_a_growing_delay_and_recovers():
    def sync(cycle):
        if cycle < 8:
            raise desktop.DesktopImportError("db locked")
        return [], True

    watch = Watch(sync)
    assert watch.run(17).exit_code == 0, watch.result.output
    # retried 2, 4 and 8 seconds after each failure, then every cycle again
    assert watch.synced_at == [0, 2, 6, 14, 15, 16]
    # signal-cli stands in only while Desktop is failing
    assert watch.received_at == list(range(14))
    assert watch.result.output.count("desktop sync error: db locked") == 1


def test_desktop_backoff_stops_growing_at_five_minutes():
    def sync(cycle):
        raise desktop.DesktopImportError("no key")

    watch = Watch(sync)
    watch.run(12, step=300)
    assert watch.synced_at == list(range(12))


def test_a_healthy_desktop_still_drains_a_running_daemon():
    watch = Watch(alive=True)
    watch.run(3)
    assert watch.synced_at == watch.received_at == [0, 1, 2]


def test_a_healthy_desktop_runs_no_direct_receive_without_a_daemon():
    watch = Watch(alive=False)
    watch.run(3)
    assert watch.received_at == []


def test_missing_signal_cli_does_not_stop_a_watcher_that_has_desktop():
    def sync(cycle):
        raise desktop.DesktopImportError("db locked")

    def receive(cycle):
        raise SignalCliNotFoundError("signal-cli not found on PATH")

    watch = Watch(sync, receive)
    assert watch.run(4).exit_code == 0, watch.result.output
    assert watch.result.output.count("signal-cli not found") == 1
    assert 2 in watch.synced_at


# ── only new messages are printed and posted ─────────────────────────────────

def test_messages_from_a_desktop_sync_are_printed_and_posted():
    watch = Watch(lambda cycle: ([_msg("from desktop")], True) if cycle == 1 else ([], True))
    watch.run(3, "--webhook", HOOK)
    assert _posted(watch) == [["from desktop"]]
    assert "from desktop" in watch.result.output
    assert watch.post.await_args.kwargs == {"trusted": True}


def test_a_first_full_import_prints_and_posts_nothing():
    watch = Watch(lambda cycle: ([_msg("old history")], False))
    watch.run(1, "--webhook", HOOK)
    assert watch.post.await_args_list == []
    assert "old history" not in watch.result.output


def test_only_the_newest_200_of_a_cycle_go_out():
    many = [_msg(f"m{n}", ts=1_700_000_000_000 + n) for n in range(250)]
    watch = Watch(lambda cycle: (list(reversed(many)), True))
    watch.run(1, "--webhook", HOOK)
    assert _posted(watch) == [[f"m{n}" for n in range(50, 250)]]
    assert "50 older" in watch.result.output


def test_a_message_seen_by_both_legs_is_posted_once():
    seen_live, seen_on_desktop = _msg("both"), _msg("both")

    def sync(cycle):
        new = []
        store.save_messages_batch([seen_on_desktop], OWN, new)
        return new, True

    def receive(cycle):
        return [seen_live] if store.save_message(seen_live, OWN) else []

    watch = Watch(sync, receive, alive=True)
    watch.run(3, "--webhook", HOOK)
    assert _posted(watch) == [["both"]]


def test_what_was_read_before_a_receive_failed_still_goes_out():
    def receive(cycle):
        error = SignalError("signal-cli receive failed: boom; 1 new message read before that was saved")
        error.received = [_msg("saved then failed")]
        raise error

    watch = Watch(receive=receive, desktop_present=False)
    watch.run(1, "--webhook", HOOK)
    assert _posted(watch) == [["saved then failed"]]


def test_a_configured_url_is_not_marked_trusted(monkeypatch):
    monkeypatch.setattr("signal_mcp.config.get_webhook_url", lambda: HOOK)
    watch = Watch(receive=lambda cycle: [_msg()], desktop_present=False)
    watch.run(1)
    assert watch.post.await_args.kwargs == {"trusted": False}


@pytest.mark.parametrize("error", [
    DaemonAutoReceiveError("the daemon receives by itself"),
    SignalError("signal-cli receive failed: nope"),
])
def test_a_repeated_notice_is_logged_once(error):
    def receive(cycle):
        raise error

    watch = Watch(receive=receive, desktop_present=False)
    watch.run(4)
    assert watch.result.output.count(str(error)) == 1


def test_a_busy_account_is_not_a_notice():
    def receive(cycle):
        raise ReceiveBusyError("another signal-mcp process is receiving")

    watch = Watch(receive=receive, desktop_present=False)
    watch.run(3)
    assert "another signal-mcp process" not in watch.result.output
    assert watch.received_at == [0, 1, 2]


# ── quiet ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_quiet_prints_no_message_bodies_but_still_posts(extra):
    watch = Watch(receive=lambda cycle: [_msg("secret body")], desktop_present=False)
    watch.run(1, "--quiet", "--webhook", HOOK, *extra)
    assert watch.result.exit_code == 0, watch.result.output
    assert "secret body" not in watch.result.output
    assert _posted(watch) == [["secret body"]]


def test_install_service_passes_quiet(tmp_path, monkeypatch):
    plist_path = tmp_path / "watch.plist"
    monkeypatch.setattr(cli_mod, "PLIST_PATH", plist_path)
    with patch("platform.system", return_value="Darwin"), \
         patch("signal_mcp.cli._find_binary_args", return_value=["/usr/local/bin/signal-mcp"]), \
         patch("subprocess.run", return_value=MagicMock(returncode=0, stderr="")):
        CliRunner().invoke(cli, ["install-service", "--send-scheduled"])
    args = plistlib.loads(plist_path.read_bytes())["ProgramArguments"]
    assert args[1:] == ["receive", "--watch", "--quiet", "--send-scheduled"]


def test_desktop_sync_hands_back_only_what_was_new(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite"
    db.write_bytes(b"x")
    config = tmp_path / "config.json"
    config.write_text('{"encryptedKey": "00"}')
    for name, value in (("SIGNAL_DB", db), ("SIGNAL_CONFIG", config),
                        ("_get_db_key_hex", lambda key: "aa"), ("detect_account", lambda: OWN),
                        ("_decrypt_db_to_temp", lambda key, path: tmp_path / "plain.db"),
                        ("_read_conversation_names", lambda path: []), ("_max_received", lambda path: 5),
                        ("_read_messages_from_plain_db", lambda *a, **k: [_msg("old"), _msg("new", ts=1_700_000_000_001)])):
        monkeypatch.setattr(desktop, name, value)
    store.save_message(_msg("old"), OWN)
    new = []
    result = desktop.sync_from_desktop(inserted=new)
    assert [m.body for m in new] == ["new"] and result["imported"] == 1


# ── doctor next to a watcher ─────────────────────────────────────────────────

def _doctor(tmp_path, monkeypatch, receive=None, service_args=None):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client._daemon_alive = AsyncMock(return_value=True)
    client.list_devices = AsyncMock(return_value=[{"id": 1, "name": "Phone"}])
    client.receive = receive or AsyncMock(return_value=[])
    plist = tmp_path / "watch.plist"
    if service_args:
        plist.write_bytes(plistlib.dumps({"ProgramArguments": ["signal-mcp", *service_args]}))
    monkeypatch.setattr(cli_mod, "PLIST_PATH", plist)
    monkeypatch.setattr(cli_mod, "SYSTEMD_SERVICE_PATH", tmp_path / "none.service")
    monkeypatch.setattr("signal_mcp.config.is_service_installed", lambda: bool(service_args))
    with patch("signal_mcp.cli.check_signal_cli_version"), \
         patch("signal_mcp.cli.detect_account", return_value=OWN), \
         patch("signal_mcp.cli.SignalClient", return_value=client), \
         patch("signal_mcp.cli.get_account_data_dir", return_value=tmp_path):
        return CliRunner().invoke(cli, ["doctor"]), client


def test_doctor_takes_at_most_one_message_and_says_the_watcher_misses_it(tmp_path, monkeypatch):
    result, client = _doctor(tmp_path, monkeypatch, AsyncMock(return_value=[_msg("private")]),
                             ["receive", "--watch", "--quiet"])
    assert result.exit_code == 0, result.output
    assert client.receive.await_args.kwargs["max_messages"] == 1
    assert "will not print or post" in result.output and "private" not in result.output


def test_doctor_hints_at_a_service_installed_without_quiet(tmp_path, monkeypatch):
    result, _ = _doctor(tmp_path, monkeypatch, service_args=["receive", "--watch", "--send-scheduled"])
    assert result.exit_code == 0, result.output
    assert "--quiet" in result.output
    assert "signal-mcp uninstall-service" in result.output
    assert "install-service --send-scheduled" in result.output


@pytest.mark.parametrize("args", [None, ["receive", "--watch", "--quiet"]])
def test_doctor_gives_no_quiet_hint_otherwise(tmp_path, monkeypatch, args):
    result, _ = _doctor(tmp_path, monkeypatch, service_args=args)
    assert "--quiet" not in result.output and "will not print or post" not in result.output


def test_doctor_reads_a_systemd_unit_too(tmp_path, monkeypatch):
    unit = tmp_path / "watch.service"
    unit.write_text("[Service]\nExecStart=/usr/bin/signal-mcp receive --watch\n")
    monkeypatch.setattr(cli_mod, "PLIST_PATH", tmp_path / "none.plist")
    monkeypatch.setattr(cli_mod, "SYSTEMD_SERVICE_PATH", unit)
    monkeypatch.setattr("signal_mcp.config.is_service_installed", lambda: True)
    assert cli_mod._service_args() == ["/usr/bin/signal-mcp", "receive", "--watch"]


# ── a Desktop import that fails part of the way ──────────────────────────────

@pytest.mark.parametrize("incremental, posted", [(True, [["stored before it failed"]]), (False, [])])
def test_rows_stored_before_a_desktop_import_failed_still_go_out(incremental, posted):
    watch = Watch(desktop_present=True)

    def sync(inserted=None, **kwargs):
        if watch.cycle:
            return {"imported": 0, "incremental": True}
        inserted.append(_msg("stored before it failed"))
        error = desktop.DesktopImportError("database is locked")
        error.incremental = incremental
        raise error

    watch._sync = sync
    watch.run(1, "--webhook", HOOK)
    assert _posted(watch) == posted


# ── a webhook changed while watching ─────────────────────────────────────────

OTHER_HOOK = "http://127.0.0.1:9999/other"


def _changing(cycle):
    if cycle == 1:
        set_webhook_url(None)
    if cycle == 2:
        set_webhook_url(OTHER_HOOK)
    return [_msg(f"m{cycle}", ts=1_700_000_000_000 + cycle)]


def _sent_to(watch):
    return [(call.args[0], call.args[1][0].body) for call in watch.post.await_args_list]


def test_a_cleared_or_replaced_webhook_takes_effect_while_watching():
    set_webhook_url(HOOK)
    watch = Watch(receive=_changing, desktop_present=False)
    watch.run(3)
    assert _sent_to(watch) == [(HOOK, "m0"), (OTHER_HOOK, "m2")]


def test_a_webhook_given_on_the_command_line_stays():
    set_webhook_url(HOOK)
    watch = Watch(receive=_changing, desktop_present=False)
    watch.run(3, "--webhook", HOOK)
    assert _sent_to(watch) == [(HOOK, "m0"), (HOOK, "m1"), (HOOK, "m2")]

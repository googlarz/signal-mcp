"""The Desktop watch loop only decrypts the database again when it actually changed."""

import os
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

import signal_mcp.desktop as _desktop
import signal_mcp.store as _store_mod
from signal_mcp.cli import cli
from signal_mcp.desktop import DesktopImportBusy


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(_store_mod, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(_store_mod, "_initialized_paths", set())
    if getattr(_store_mod._thread_local, "conn", None) is not None:
        _store_mod._thread_local.conn.close()
        _store_mod._thread_local.conn = None


@pytest.fixture
def signal_db(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite"
    db.write_bytes(b"db")
    monkeypatch.setattr(_desktop, "SIGNAL_DB", db)
    return db


def _wal(db):
    return db.with_name(db.name + "-wal")


# ── fingerprint ───────────────────────────────────────────────────────────────

def test_fingerprint_is_stable_for_untouched_files(signal_db):
    _wal(signal_db).write_bytes(b"w")
    assert _desktop.db_fingerprint() == _desktop.db_fingerprint() is not None


@pytest.mark.parametrize("change", [
    lambda db: db.write_bytes(b"db-grown"),
    lambda db: os.utime(db, ns=(1, 1)),
    lambda db: _wal(db).write_bytes(b""),
    lambda db: _wal(db).write_bytes(b"new frames"),
])
def test_fingerprint_changes_with_the_db_or_its_wal(signal_db, change):
    before = _desktop.db_fingerprint()
    change(signal_db)
    assert _desktop.db_fingerprint() != before


def test_fingerprint_is_unknown_without_a_database(signal_db):
    signal_db.unlink()
    assert _desktop.db_fingerprint() is None


# ── watch loop ────────────────────────────────────────────────────────────────

def _run_watch(steps):
    """Run `receive --watch`; each step is called before one cycle, the sync mock is returned."""
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client._daemon_alive = AsyncMock(return_value=False)
    client.receive_direct = AsyncMock(side_effect=AssertionError("left Desktop mode"))
    remaining = list(steps)
    outcomes = []
    sync = MagicMock()

    def _next_step():
        if not remaining:
            raise KeyboardInterrupt()
        step = remaining.pop(0)
        outcome = step.get("sync", {"imported": 0})
        if "before" in step:
            step["before"]()
        sync.side_effect = outcome if isinstance(outcome, BaseException) else None
        sync.return_value = outcome
        outcomes.append(sync.call_count)

    async def _sleep(_):
        _next_step()

    _next_step()
    with patch("signal_mcp.cli.SignalClient", return_value=client), \
         patch("signal_mcp.desktop.sync_from_desktop", sync), \
         patch("asyncio.sleep", side_effect=_sleep):
        result = CliRunner().invoke(cli, ["receive", "--watch"])
    assert result.exit_code == 0, result.output
    outcomes.append(sync.call_count)
    # calls made during each cycle
    return [b - a for a, b in zip(outcomes, outcomes[1:])]


def test_unchanged_database_is_imported_only_once(signal_db):
    assert _run_watch([{}, {}, {}]) == [1, 0, 0]


def test_changed_database_or_wal_is_imported_again(signal_db):
    calls = _run_watch([
        {},
        {"before": lambda: _wal(signal_db).write_bytes(b"frame")},
        {},
        {"before": lambda: signal_db.write_bytes(b"checkpointed")},
        {},
    ])
    assert calls == [1, 1, 0, 1, 0]


@pytest.mark.parametrize("failure", [
    DesktopImportBusy("busy"),
    subprocess.TimeoutExpired("sqlcipher", 60),
])
def test_busy_or_failed_import_is_retried_on_unchanged_files(signal_db, failure):
    assert _run_watch([{"sync": failure}, {}, {}]) == [1, 1, 0]


def test_change_arriving_during_an_import_is_picked_up_next_cycle(signal_db, monkeypatch):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client._daemon_alive = AsyncMock(return_value=False)
    calls = [0]
    sleeps = [0]

    def _sync(**kwargs):
        calls[0] += 1
        if calls[0] == 1:
            _wal(signal_db).write_bytes(b"written mid-import")
        return {"imported": 0}

    async def _sleep(_):
        sleeps[0] += 1
        if sleeps[0] == 4:
            raise KeyboardInterrupt()

    with patch("signal_mcp.cli.SignalClient", return_value=client), \
         patch("signal_mcp.desktop.sync_from_desktop", side_effect=_sync), \
         patch("asyncio.sleep", side_effect=_sleep):
        result = CliRunner().invoke(cli, ["receive", "--watch"])
    assert result.exit_code == 0, result.output
    assert calls[0] == 2

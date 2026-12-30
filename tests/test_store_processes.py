"""The store is shared by the MCP server, the watcher and the CLI: several processes at once."""

import sqlite3
import subprocess
import sys
import time

import pytest

_CHILD = """
import sys, time
from pathlib import Path
from signal_mcp import store
store.DB_PATH = Path(sys.argv[1])
go, mode = Path(sys.argv[2]), sys.argv[3]
if mode == "vote":
    store.init_db()
Path(sys.argv[4]).touch()
while not go.exists():
    time.sleep(0.001)
if mode == "vote":
    for _ in range(500):
        store.get_and_increment_vote_count("+15550000001", 1000)
else:
    store.init_db()
    assert store.get_stats()["total_messages"] == 0
"""


def _run_together(tmp_path, db, mode, count=2):
    go = tmp_path / f"go-{db.name}-{mode}"
    ready = [tmp_path / f"ready-{db.name}-{mode}-{i}" for i in range(count)]
    procs = [
        subprocess.Popen([sys.executable, "-c", _CHILD, str(db), str(go), mode, str(r)],
                         stderr=subprocess.PIPE, text=True)
        for r in ready
    ]
    try:
        deadline = time.monotonic() + 30
        while not all(r.exists() for r in ready):
            assert time.monotonic() < deadline, "children did not start"
            dead = [p for p in procs if p.poll() is not None]
            assert not dead, dead[0].communicate()[1]
            time.sleep(0.005)
        go.touch()
        for p in procs:
            _, err = p.communicate(timeout=60)
            assert p.returncode == 0, err
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()


def test_two_processes_initialise_a_new_database(tmp_path):
    for round_ in range(5):
        _run_together(tmp_path, tmp_path / f"new{round_}.db", "init", count=4)


def test_two_processes_vote_without_losing_a_count(tmp_path):
    db = tmp_path / "votes.db"
    _run_together(tmp_path, db, "init", count=1)  # so only the votes can collide here
    _run_together(tmp_path, db, "vote")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT vote_count FROM poll_votes").fetchone()[0] == 1000


def test_busy_timeout_is_set_before_anything_else(tmp_path, monkeypatch):
    from signal_mcp import store

    statements = []
    real = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    monkeypatch.setattr(store.sqlite3, "connect", traced)
    store.init_db()
    assert statements[0] == "PRAGMA busy_timeout=5000"
    assert "BEGIN IMMEDIATE" in statements
    store._thread_local.conn.close()


def test_schema_setup_retries_while_the_database_is_busy(tmp_path, monkeypatch):
    from signal_mcp import store

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    real, calls = store._write_schema, []

    def busy_twice(*args):
        calls.append(1)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")
        return real(*args)

    monkeypatch.setattr(store, "_write_schema", busy_twice)
    store.init_db()
    assert len(calls) == 3
    store._thread_local.conn.close()

    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    monkeypatch.setattr(store, "_write_schema", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")))
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        store.init_db()
    store._thread_local.conn.close()

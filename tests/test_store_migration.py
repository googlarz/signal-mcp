"""The 1.45.0 migration merges exact twins (an MCP send and its Desktop import) and nothing else."""

import json
import sqlite3
import stat
import subprocess
import sys

import pytest

from signal_mcp import config, store

OWN = "+15550000000"
ALICE, BOB = "+15550000001", "+15550000002"

# The schema as signal-mcp 1.44.5 left it.
SCHEMA_1_44_5 = """
CREATE TABLE messages (
    id TEXT PRIMARY KEY, sender TEXT NOT NULL, recipient TEXT, body TEXT NOT NULL DEFAULT '',
    timestamp INTEGER NOT NULL, group_id TEXT, quote_id TEXT, is_read INTEGER NOT NULL DEFAULT 0,
    extras TEXT);
CREATE TABLE attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT NOT NULL REFERENCES messages(id),
    content_type TEXT NOT NULL, filename TEXT NOT NULL, local_path TEXT, size INTEGER);
CREATE VIRTUAL TABLE messages_fts USING fts5(
    id UNINDEXED, body, sender, content=messages, content_rowid=rowid);
CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, id, body, sender) VALUES (new.rowid, new.id, new.body, new.sender);
END;
CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, id, body, sender)
    VALUES ('delete', old.rowid, old.id, old.body, old.sender);
END;
"""

# (id, sender, recipient, body, timestamp, group_id, quote_id, is_read, extras)
TWINS = [
    (f"sent_1000_{ALICE}", OWN, ALICE, "twin ", 1000, None, None, 0, json.dumps({"files": ["a.txt"]})),
    ("1000", OWN, ALICE, "twin", 1000, None, "900", 1, json.dumps({"other": 1})),
    ("2000", OWN, None, "group twin", 2000, "g1", None, 1, None),
    ("sent_2000_g1", OWN, None, "group twin", 2000, "g1", None, 1, None),
]
OTHERS = [
    (f"sent_3000_{ALICE}", OWN, ALICE, "no twin", 3000, None, None, 1, None),
    (f"sent_4000_{ALICE}", OWN, ALICE, "one body", 4000, None, None, 1, None),
    ("4000", OWN, ALICE, "another body", 4000, None, None, 1, None),
    (f"sent_5000_{ALICE}", OWN, ALICE, "same", 5000, None, None, 1, None),
    ("5000", BOB, None, "same", 5000, None, None, 0, None),
    (f"sent_6000_{ALICE}", OWN, ALICE, "same", 6000, None, None, 1, None),
    ("6000", OWN, BOB, "same", 6000, None, None, 1, None),
    ("sent_7000_g1", OWN, None, "same", 7000, "g1", None, 1, None),
    ("7000", OWN, None, "same", 7000, "g2", None, 1, None),
    ("8000", ALICE, None, "", 8000, None, None, 0, None),
    (f"sent_9000_{ALICE}", OWN, ALICE, "near", 9000, None, None, 1, None),
    ("9001", OWN, ALICE, "near", 9001, None, None, 1, None),
]


def build_old_db(path, rows):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_1_44_5)
    conn.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def dump(path):
    conn = sqlite3.connect(path)
    try:
        return (conn.execute("PRAGMA user_version").fetchone()[0],
                conn.execute("SELECT * FROM messages ORDER BY rowid").fetchall())
    finally:
        conn.close()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "messages.db"
    monkeypatch.setattr(store, "DB_PATH", path)
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    yield path
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


def backup_of(path):
    return path.with_name(path.name + ".pre-1.45.bak")


def reinit(monkeypatch):
    monkeypatch.setattr(store, "_initialized_paths", set())
    store.init_db()


def test_only_exact_twins_are_merged(db):
    build_old_db(db, TWINS + OTHERS)
    conn = sqlite3.connect(db)
    conn.executemany("INSERT INTO attachments (message_id, content_type, filename) VALUES (?,?,?)",
                     [("1000", "text/plain", "a.txt"), (f"sent_1000_{ALICE}", "text/plain", "a.txt"),
                      ("sent_2000_g1", "image/png", "p.png")])
    conn.commit()
    conn.close()

    store.init_db()

    version, rows = dump(db)
    assert version == 1
    kept = {r[0]: r for r in rows}
    assert set(kept) == {f"sent_1000_{ALICE}", "2000"} | {r[0] for r in OTHERS}
    assert [r for r in rows if r[0] in {o[0] for o in OTHERS}] == OTHERS
    first = kept[f"sent_1000_{ALICE}"]
    assert first[6] == "900" and first[7] == 1  # quote id and read state from the twin
    assert json.loads(first[8]) == {"files": ["a.txt"], "other": 1}
    with store._db() as c:
        assert sorted(tuple(r) for r in c.execute("SELECT message_id, filename FROM attachments")) == [
            ("2000", "p.png"), (f"sent_1000_{ALICE}", "a.txt")]
        c.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)")


def test_backup_is_private_complete_and_never_overwritten(db, monkeypatch):
    build_old_db(db, TWINS)
    store.init_db()
    backup = backup_of(db)
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert dump(backup) == (0, TWINS)
    after, content = dump(db), backup.read_bytes()

    reinit(monkeypatch)
    assert dump(db) == after and backup.read_bytes() == content


def test_no_twins_means_no_backup(db):
    build_old_db(db, OTHERS)
    store.init_db()
    assert dump(db) == (1, OTHERS)
    assert not backup_of(db).exists()


def test_a_backup_failure_leaves_the_data_and_the_version(db, monkeypatch):
    build_old_db(db, TWINS + OTHERS)

    def full_disk(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_write_backup", full_disk)
    store.init_db()
    assert dump(db) == (0, TWINS + OTHERS)
    assert store.get_stats()["total_messages"] == len(TWINS + OTHERS)  # the store still works


def test_an_older_backup_that_lacks_the_twins_blocks_the_merge(db):
    build_old_db(backup_of(db), OTHERS)
    build_old_db(db, TWINS)
    store.init_db()
    assert dump(db) == (0, TWINS)
    assert dump(backup_of(db)) == (0, OTHERS)


def test_two_processes_migrate_once(db, tmp_path):
    rows = []
    for i in range(1, 3001):
        rows.append((f"sent_{i}_{ALICE}", OWN, ALICE, f"m{i}", i, None, None, 1, None))
        rows.append((str(i), OWN, ALICE, f"m{i}", i, None, None, 1, None))
    build_old_db(db, rows)
    code = ("import sys; from pathlib import Path; from signal_mcp import store\n"
            "store.DB_PATH = Path(sys.argv[1]); store.init_db()")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(db)], stderr=subprocess.PIPE, text=True)
             for _ in range(2)]
    said = ""
    for p in procs:
        _, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
        said += err
    assert said.count(str(backup_of(db))) == 1, said  # one of them made the copy and said where
    version, left = dump(db)
    assert version == 1 and len(left) == 3000
    assert len(dump(backup_of(db))[1]) == 6000
    assert sorted(x.name for x in tmp_path.glob("messages.db*bak*")) == ["messages.db.pre-1.45.bak"]


@pytest.mark.parametrize("delete", [
    lambda: store.clear_store(),
    lambda: store.delete_conversation_messages(ALICE),
    lambda: store.delete_conversation_messages("+15550009999"),  # no live row: the copy may still have some
    lambda: store.prune_old_messages(days=1),
], ids=["clear", "conversation", "conversation-with-no-live-row", "prune"])
def test_deleting_messages_removes_the_backup_and_the_failed_envelopes(db, delete):
    build_old_db(db, TWINS)
    store.init_db()
    leftover = db.with_name(db.name + ".pre-1.45.bak.tmp")  # a copy cut short by a kill
    leftover.write_bytes(b"half a database")
    assert backup_of(db).exists()
    config.FAILED_ENVELOPES_FILE.write_text('{"dataMessage": {"message": "secret"}}\n')  # raw message text

    delete()

    assert not backup_of(db).exists() and not leftover.exists()
    assert not config.FAILED_ENVELOPES_FILE.exists()


def test_the_backup_path_is_logged_once(db, monkeypatch, caplog):
    build_old_db(db, TWINS)
    store.init_db()
    reinit(monkeypatch)
    assert caplog.text.count(str(backup_of(db))) == 1

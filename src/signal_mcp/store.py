"""Local SQLite message store — persists received messages for history and search."""

import csv
import io
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import config as _config
from .models import Attachment, Message

logger = logging.getLogger(__name__)

DB_PATH = Path.home() / ".local" / "share" / "signal-mcp" / "messages.db"

_initialized_paths: set[str] = set()  # paths already schema-initialized
_thread_local = threading.local()  # per-thread connection cache
_init_lock = threading.Lock()  # a new database must be set up by one thread at a time


_BUSY_ATTEMPTS = 40
_BUSY_PAUSE = 0.05


def is_busy(error: Exception) -> bool:
    """Whether *error* is another process holding the database, so trying again can help."""
    return isinstance(error, sqlite3.OperationalError) and ("locked" in str(error) or "busy" in str(error))


def _retry_busy(action):
    """Run *action*, again (a bounded number of times) while another process holds the database."""
    for attempt in range(_BUSY_ATTEMPTS):
        try:
            return action()
        except sqlite3.OperationalError as e:
            if not is_busy(e) or attempt == _BUSY_ATTEMPTS - 1:
                raise
            time.sleep(_BUSY_PAUSE)


def _connect() -> sqlite3.Connection:
    """Return the cached per-thread connection, creating it if needed."""
    conn = getattr(_thread_local, "conn", None)
    if conn is not None:
        return conn
    _config.private_dir(DB_PATH.parent)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")  # first: every statement below may have to wait
    # Switching a new database to WAL reports "locked" at once instead of waiting.
    _retry_busy(lambda: conn.execute("PRAGMA journal_mode=WAL"))
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-16000")   # 16 MB page cache
    conn.execute("PRAGMA temp_store=memory")
    conn.execute("PRAGMA mmap_size=134217728")  # 128 MB memory-mapped I/O
    _thread_local.conn = conn
    # Restrict permissions to owner-only on first creation
    try:
        DB_PATH.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return conn


@contextmanager
def _db(immediate: bool = False):
    """A transaction on this thread's connection.

    immediate: take the write lock before the first read, for anything that reads and then
    writes what it read -- otherwise two processes can both act on the old value.
    """
    conn = _connect()
    if getattr(_thread_local, "joined", False):  # inside write_lock(): it commits or rolls back
        yield conn
        return
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:  # an open transaction would poison the cached connection
        conn.rollback()
        raise
    # Connection is kept open for reuse — not closed here


@contextmanager
def write_lock():
    """One write transaction around several store calls, so no delete can come between them."""
    init_db()
    with _db(immediate=True):
        _thread_local.joined = True
        try:
            yield
        finally:
            _thread_local.joined = False


def deletion_mark() -> str | None:
    """Changes whenever the user deletes messages or set-aside envelopes."""
    return get_meta("deletions")


def init_db() -> None:
    if str(DB_PATH) in _initialized_paths:
        return
    with _init_lock:
        _create_schema()


_SCHEMA = """
    CREATE TABLE IF NOT EXISTS messages (
        id          TEXT PRIMARY KEY,
        sender      TEXT NOT NULL,
        recipient   TEXT,
        body        TEXT NOT NULL DEFAULT '',
        timestamp   INTEGER NOT NULL,
        group_id    TEXT,
        quote_id    TEXT,
        is_read     INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS attachments (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id   TEXT NOT NULL REFERENCES messages(id),
        content_type TEXT NOT NULL,
        filename     TEXT NOT NULL,
        local_path   TEXT,
        size         INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_attachments_message ON attachments(message_id);
    CREATE INDEX IF NOT EXISTS idx_messages_sender    ON messages(sender);
    CREATE INDEX IF NOT EXISTS idx_messages_group     ON messages(group_id);
    CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp);
    CREATE INDEX IF NOT EXISTS idx_messages_sender_ts    ON messages(sender, timestamp);
    CREATE INDEX IF NOT EXISTS idx_messages_group_ts     ON messages(group_id, timestamp);
    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        id UNINDEXED,
        body,
        sender,
        content=messages,
        content_rowid=rowid
    );
    CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, id, body, sender)
        VALUES (new.rowid, new.id, new.body, new.sender);
    END;
    CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, id, body, sender)
        VALUES ('delete', old.rowid, old.id, old.body, old.sender);
    END;
    CREATE TABLE IF NOT EXISTS conversations (
        id   TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        type TEXT NOT NULL DEFAULT 'direct'
    );
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS scheduled_messages (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        recipient   TEXT,
        group_id    TEXT,
        message     TEXT NOT NULL,
        send_at     TEXT NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S', 'now')),
        status      TEXT NOT NULL DEFAULT 'pending',
        error       TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_scheduled_status ON scheduled_messages(status, send_at);
    -- signal-cli's sendPollVote requires a "vote-count" that must increase by 1
    -- each time this account votes on a given poll (identified by the poll
    -- message's author+timestamp, not a separate poll ID — signal-cli has none).
    CREATE TABLE IF NOT EXISTS poll_votes (
        poll_author    TEXT NOT NULL,
        poll_timestamp INTEGER NOT NULL,
        vote_count     INTEGER NOT NULL,
        PRIMARY KEY (poll_author, poll_timestamp)
    );
"""


def _statements(script: str):
    """Split a script, because executescript() would commit the surrounding transaction."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ""


def _write_schema(conn: sqlite3.Connection) -> None:
    for statement in _statements(_SCHEMA):
        conn.execute(statement)
    # Migrate: add recipient column if upgrading from pre-1.1 schema
    try:
        conn.execute("ALTER TABLE messages ADD COLUMN recipient TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: optional incoming-message data (mentions, previews, polls, ...) as JSON
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
    if "extras" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN extras TEXT")
    # Migrate: when a scheduled message was claimed for sending (epoch seconds)
    sched_cols = {r["name"] for r in conn.execute("PRAGMA table_info(scheduled_messages)")}
    if "claimed_at" not in sched_cols:
        try:
            conn.execute("ALTER TABLE scheduled_messages ADD COLUMN claimed_at INTEGER")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise  # otherwise another process added it first
    # Indexes on recipient must be created after migration (column may have just been added)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_recipient_ts ON messages(recipient, timestamp)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_unread "
        "ON messages(is_read, sender, timestamp) WHERE is_read = 0"
    )


def _create_schema() -> None:
    db_key = str(DB_PATH)
    if db_key in _initialized_paths:
        return

    def setup():
        with _db(immediate=True) as conn:
            _write_schema(conn)

    _retry_busy(setup)
    try:
        _retry_busy(_migrate)
    except Exception as e:  # nothing was changed; the store works as before and a later start retries
        logger.warning("could not merge duplicate messages in %s, leaving them: %s", DB_PATH, e)
    _initialized_paths.add(db_key)


# ── 1.45.0 migration: one row per message ────────────────────────────────────

_SCHEMA_VERSION = 1


def _find_twins(conn: sqlite3.Connection) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
    """(keep, drop) pairs: an MCP send ("sent_..." id) and the same message stored once more
    from another source -- same time, sender, conversation and text. The older row is kept."""
    rows = conn.execute(
        "SELECT rowid AS row_no, * FROM messages WHERE timestamp IN"
        " (SELECT timestamp FROM messages WHERE substr(id, 1, 5) = 'sent_')"
        " ORDER BY timestamp, rowid"
    ).fetchall()
    pairs, used = [], set()
    by_time: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        by_time.setdefault(row["timestamp"], []).append(row)
    for group in by_time.values():
        others = [r for r in group if not r["id"].startswith("sent_")]
        for sent in (r for r in group if r["id"].startswith("sent_")):
            for other in others:
                if (other["id"] not in used and other["sender"] == sent["sender"]
                        and other["body"].strip() == sent["body"].strip()
                        and _same_message(conn, (sent["sender"], sent["recipient"], sent["group_id"], sent["body"]),
                                          (other["sender"], other["recipient"], other["group_id"],
                                           other["body"]), "")):
                    used.add(other["id"])
                    pairs.append(tuple(sorted((sent, other), key=lambda r: r["row_no"])))
                    break
    return pairs


def _backup_path() -> Path:
    return DB_PATH.with_name(DB_PATH.name + ".pre-1.45.bak")


def _after_user_delete(conn: sqlite3.Connection) -> None:
    """Call inside the deleting transaction: what the user removed must not survive or come back."""
    _remove_side_copies()
    _count_deletion(conn)
    # Signal Desktop still has the messages; its sync must not import them again (see sync_from_desktop)
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('desktop_deleted_at', ?)",
                 (str(int(time.time() * 1000)),))
    conn.execute("INSERT OR REPLACE INTO meta (key, value)"
                 " SELECT 'desktop_delete_floor', value FROM meta WHERE key = 'desktop_last_received'")


def _count_deletion(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES ('deletions', '1')"
                 " ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")


def rewrite_failed_envelopes(lines: list[bytes]) -> None:
    """Replace the file of set-aside envelopes, owner-only; no lines removes it."""
    path = _config.FAILED_ENVELOPES_FILE
    if not lines:
        path.unlink(missing_ok=True)
        return
    fd, part = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")  # 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(b"".join(line + b"\n" for line in lines))
        os.replace(part, path)
    finally:
        Path(part).unlink(missing_ok=True)


def _envelope_of(line: bytes) -> tuple[dict, dict]:
    """(envelope data, message) of a set-aside line; raises if it can't be read."""
    data = json.loads(line)
    data = data.get("envelope", data)
    sent = (data.get("syncMessage") or {}).get("sentMessage")
    message = sent or data.get("editMessage") or data.get("dataMessage") or {}
    if edit := message.get("editMessage") or (message if "targetSentTimestamp" in message else None):
        message = (edit.get("dataMessage") or {}) | {k: v for k, v in message.items() if k.startswith("destination")}
    return data, message


def _in_conversation(line: bytes, recipient: str, own_number: str) -> bool:
    """Whether a set-aside line belongs to what deleting *recipient* covers (see _conversation_where)."""
    try:
        data, message = _envelope_of(line)
        if group := (message.get("groupInfo") or {}).get("groupId"):
            return group == recipient
        if "syncMessage" in data:
            return recipient in [message.get(k) for k in ("destination", "destinationNumber", "destinationUuid")]
        return recipient != own_number and recipient in [data.get(k) for k in ("source", "sourceNumber", "sourceUuid")]
    except (ValueError, AttributeError):  # cut off: go by whether it names them
        return recipient.encode() in line


def _older_than(line: bytes, cutoff_ms: int) -> bool:
    try:
        data, message = _envelope_of(line)
        return (message.get("timestamp") or data.get("timestamp")) < cutoff_ms
    except (ValueError, AttributeError, TypeError):
        return False  # its age can't be told


def _drop_set_aside(conn: sqlite3.Connection, covered) -> None:
    """Remove the set-aside envelopes a delete covers, when it has no stored message to remove."""
    path = _config.FAILED_ENVELOPES_FILE
    if not path.exists():
        return
    lines = path.read_bytes().splitlines()
    kept = [line for line in lines if not covered(line)]
    if len(kept) < len(lines):
        rewrite_failed_envelopes(kept)
        _count_deletion(conn)


def _remove_side_copies() -> None:
    """Message text kept outside the database must not outlive what the user deletes: the copy
    made before the merge, and the envelopes that could not be processed."""
    path = _backup_path()
    failed = _config.FAILED_ENVELOPES_FILE
    for file in (path, path.with_name(path.name + ".tmp"), failed, *failed.parent.glob(failed.name + ".*.tmp")):
        file.unlink(missing_ok=True)


def _write_backup(path: Path) -> None:
    """Copy the database to *path*, owner-only. Appears under that name only once it is complete."""
    part = path.with_name(path.name + ".tmp")
    part.unlink(missing_ok=True)
    os.close(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # VACUUM fills an empty file
    # a second connection: VACUUM can't run inside the transaction that holds the write lock
    source = sqlite3.connect(str(DB_PATH))
    try:
        source.execute("VACUUM INTO ?", (str(part),))
    finally:
        source.close()
    with open(part, "rb+") as f:
        os.fsync(f.fileno())
    os.replace(part, path)
    logger.warning("saved a copy of the message store to %s before merging duplicate messages; "
                   "deleting or pruning messages removes it", path)


def _back_up_before_delete(doomed: list[sqlite3.Row]) -> None:
    """Make sure every row about to be deleted is in the backup; an existing one is never replaced."""
    path = _backup_path()
    if not path.exists():
        _write_backup(path)
        return
    backup = sqlite3.connect(str(path))
    try:
        for row in doomed:
            if not backup.execute("SELECT 1 FROM messages WHERE id = ? AND body = ?",
                                  (row["id"], row["body"])).fetchone():
                raise ValueError(f"{path} is from another state of the database; move it away to merge")
    finally:
        backup.close()


def _merge_twin(conn: sqlite3.Connection, keep: sqlite3.Row, drop: sqlite3.Row) -> None:
    """Move what only *drop* has onto *keep*, then delete *drop*."""
    extras = json.loads(drop["extras"] or "{}") | json.loads(keep["extras"] or "{}")
    conn.execute(
        "UPDATE messages SET recipient = ?, quote_id = ?, extras = ?, is_read = ? WHERE id = ?",
        (keep["recipient"] or drop["recipient"], keep["quote_id"] or drop["quote_id"],
         json.dumps(extras) if extras else None, max(keep["is_read"], drop["is_read"]), keep["id"]),
    )
    attachments = [Attachment(**dict(row)) for row in conn.execute(
        "SELECT content_type, filename, local_path, size FROM attachments WHERE message_id = ?", (drop["id"],))]
    conn.execute("DELETE FROM attachments WHERE message_id = ?", (drop["id"],))
    _add_attachments(conn, keep["id"], attachments)
    conn.execute("DELETE FROM messages WHERE id = ?", (drop["id"],))


def _migrate() -> None:
    with _db(immediate=True) as conn:
        # checked under the lock: another process may have just done it
        if conn.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
            return
        twins = _find_twins(conn)
        if twins:
            _back_up_before_delete([drop for _, drop in twins])
            for keep, drop in twins:
                _merge_twin(conn, keep, drop)
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _extras_json(msg: Message) -> str | None:
    # the disappearing timer has no column of its own
    timer = {"expires_in_seconds": msg.expires_in_seconds} if msg.expires_in_seconds else {}
    extras = timer | msg.extras
    return json.dumps(extras) if extras else None


# Identifiers that can prove two authors (or recipients) are different people: only two of one kind.
_COMPARABLE = (
    re.compile(r"\+\d+"),
    re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"),
)


def _differ(a: str | None, b: str | None) -> bool:
    return any(p.fullmatch(a or "") and p.fullmatch(b or "") and a.lower() != b.lower() for p in _COMPARABLE)


_LONG_BODY = 1900  # bytes: Signal cuts a longer message's body at 2 KiB and attaches the whole text


def _same_text(a: str | None, b: str | None) -> bool:
    """Whether two bodies can be one message's: either is empty, or they differ only in whitespace,
    Unicode form, mention placeholders or the cut of a long message."""
    a, b = (" ".join(unicodedata.normalize("NFC", t or "").replace("\ufffc", " ").split()) for t in (a, b))
    if not a or not b:
        return True
    short, long = sorted((a, b), key=len)
    return short == long or (len(short.encode()) >= _LONG_BODY and long.startswith(short))


def _same_author(conn: sqlite3.Connection, a: str | None, b: str | None, own_number: str) -> bool | None:
    """True: two names of one account. False: of two. None: nothing tells (a number and a UUID
    that no envelope has shown together)."""
    a, b = (a or "").lower(), (b or "").lower()
    if a and a == b or own_number and {a, b} <= {own_number, "me"}:
        return True
    if _differ(a, b):
        return False
    number, uuid = (a, b) if a.startswith("+") else (b, a)
    if not (_COMPARABLE[0].fullmatch(number) and _COMPARABLE[1].fullmatch(uuid)):
        return None
    if known := conn.execute("SELECT value FROM meta WHERE key = ?", (f"alias:{uuid}",)).fetchone():
        return known[0] == number
    other = conn.execute("SELECT 1 FROM meta WHERE substr(key, 1, 6) = 'alias:' AND value = ?", (number,))
    return False if other.fetchone() else None


def save_alias(number: str | None, uuid: str | None) -> None:
    """Remember that *number* and *uuid* name one account, as an envelope said."""
    if not (number and uuid):
        return
    init_db()
    with _db(immediate=True) as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"alias:{uuid.lower()}", number))


def _same_message(conn: sqlite3.Connection, a: tuple, b: tuple, own_number: str) -> str | None:
    """Whether two (sender, recipient, group_id, body) with one timestamp are one message.

    None: no. "author": yes, and both are certainly by one author. "text": taken for one on the
    text alone, because a live capture names an author by number and a Signal Desktop import may
    name the same one by UUID. One author needs no text: an edited message is still that message.
    """
    (a_from, a_to, a_group, a_body), (b_from, b_to, b_group, b_body) = a, b
    if (a_group or None) != (b_group or None):
        return None
    if own_number and (a_from in (own_number, "me")) != (b_from in (own_number, "me")):
        return None
    author = _same_author(conn, a_from, b_from, own_number)
    # a recipient is only set on what we sent
    to = True if a_group or not (a_to and b_to) else _same_author(conn, a_to, b_to, own_number)
    if author is False or to is False:
        return None
    if not (author and to) and not _same_text(a_body, b_body):
        return None
    return "author" if author else "text"


def _find_same(conn: sqlite3.Connection, msg: Message, own_number: str) -> str | None:
    """The id of the row that already holds *msg*, or None.

    A row taken for it on the text alone does not count when *msg* brings files and either text is
    empty: an empty text proves nothing, and the files may be somebody else's.
    """
    identity = (msg.sender, msg.recipient, msg.group_id, msg.body)
    by_text = None
    for row in conn.execute("SELECT id, sender, recipient, group_id, body FROM messages WHERE timestamp = ?",
                            (int(msg.timestamp.timestamp() * 1000),)):
        match = _same_message(conn, identity, tuple(row)[1:], own_number)
        if match == "author":
            return row["id"]
        if match and not (msg.attachments and not ((msg.body or "").strip() and row["body"].strip())):
            by_text = by_text or row["id"]
    return by_text


def stored_attachment_paths(msg: Message, own_number: str = "") -> set[str]:
    """The files already recorded for the stored copy of *msg*, so they are not copied again."""
    init_db()
    with _db() as conn:
        if not (message_id := _find_same(conn, msg, own_number)):
            return set()
        return {r["local_path"] for r in conn.execute(
            "SELECT local_path FROM attachments WHERE message_id = ?", (message_id,)) if r["local_path"]}


def _add_attachments(conn: sqlite3.Connection, message_id: str, attachments: list[Attachment]) -> None:
    """Give a stored message the files another copy of it has (a Signal Desktop import has none).
    A record counts as there when name, type and path agree; one without a path gets filled in."""
    for att in attachments:
        same = (message_id, att.content_type, att.filename)
        if conn.execute(
                "SELECT 1 FROM attachments WHERE message_id = ? AND content_type = ? AND filename = ?"
                " AND (local_path IS ? OR ? IS NULL)", (*same, att.local_path, att.local_path)).fetchone():
            continue
        if att.local_path and conn.execute(
                "UPDATE attachments SET local_path = ?, size = COALESCE(size, ?) WHERE id ="
                " (SELECT id FROM attachments WHERE message_id = ? AND content_type = ? AND filename = ?"
                " AND local_path IS NULL LIMIT 1)", (att.local_path, att.size, *same)).rowcount:
            continue
        conn.execute(
            "INSERT INTO attachments (message_id, content_type, filename, local_path, size) VALUES (?,?,?,?,?)",
            (*same, att.local_path, att.size))


def _insert(conn: sqlite3.Connection, msg: Message, own_number: str) -> bool:
    """Store *msg* unless it is already there; msg.id becomes the id it was stored under.

    The caller holds the write lock, so nothing can slip in between the look-up and the insert.
    """
    ts = int(msg.timestamp.timestamp() * 1000)
    if stored := _find_same(conn, msg, own_number):
        if msg.attachments:
            sender = conn.execute("SELECT sender FROM messages WHERE id = ?", (stored,)).fetchone()[0]
            if _same_author(conn, msg.sender, sender, own_number):  # files only for a certain match
                _add_attachments(conn, stored, msg.attachments)
        return False
    if deleted := conn.execute("SELECT value FROM meta WHERE key = ?",
                               (_tombstone_key(ts, msg.sender),)).fetchone():
        msg.extras = msg.extras | json.loads(deleted[0])
    new_id = msg.id
    if new_id == str(ts):  # another message of this millisecond may hold it
        n = 1
        while conn.execute("SELECT 1 FROM messages WHERE id = ?", (new_id,)).fetchone():
            n += 1
            new_id = f"{ts}_{n}"
    # Outgoing messages are always read; incoming start as unread
    is_read = 1 if msg.recipient is not None else int(msg.is_read)
    cur = conn.execute(
        "INSERT OR IGNORE INTO messages"
        " (id, sender, recipient, body, timestamp, group_id, quote_id, is_read, extras)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (new_id, msg.sender, msg.recipient, msg.body, ts, msg.group_id, msg.quote_id, is_read,
         _extras_json(msg)),
    )
    if cur.rowcount == 0:
        return False  # duplicate id -- AFTER INSERT trigger did NOT fire, FTS unchanged
    msg.id = new_id
    if msg.attachments:
        conn.executemany(
            "INSERT INTO attachments"
            " (message_id, content_type, filename, local_path, size) VALUES (?,?,?,?,?)",
            [(new_id, att.content_type, att.filename, att.local_path, att.size) for att in msg.attachments],
        )
    return True


def save_message(msg: Message, own_number: str = "") -> bool:
    """Save a message. Returns True if new, False if already stored.

    own_number: this account's number, which tells its own messages from everyone else's.
    """
    init_db()
    with _db(immediate=True) as conn:
        return _insert(conn, msg, own_number)


def save_messages_batch(
    messages: list[Message], own_number: str = "", inserted: list[Message] | None = None,
) -> tuple[int, int]:
    """Save multiple messages in a single transaction. Returns (imported, skipped) counts.

    Same dedup as save_message(), but avoids one commit per message -- used by bulk imports
    (e.g. Signal Desktop import) where thousands of per-message commits would dominate runtime.
    inserted: if given, the messages that were new are appended to it.
    """
    if not messages:
        return 0, 0
    init_db()
    with _db(immediate=True) as conn:
        new = [msg for msg in messages if _insert(conn, msg, own_number)]
    if inserted is not None:
        inserted += new
    return len(new), len(messages) - len(new)


def _conversation_where(recipient: str, own_number: str = "") -> tuple[str, list]:
    """Build the WHERE clause + params matching messages exchanged with *recipient*.

    A plain "sender = ? OR recipient = ?" (both bound to *recipient*) breaks for the
    self-conversation ("note to self"): outgoing messages always have sender=own_number,
    so binding own_number to that OR would match every outgoing message to anyone, not
    just notes to self. When recipient is our own number, require both sides to match.
    """
    if own_number and recipient == own_number:
        return "group_id IS NULL AND sender = ? AND recipient = ?", [recipient, recipient]
    # Written as three independent branches rather than
    # "group_id = ? OR (group_id IS NULL AND (sender = ? OR recipient = ?))" so SQLite
    # can use the sender/recipient/group_id indexes directly instead of first scanning
    # every direct message via "group_id IS NULL" -- same result, ~50x faster measured
    # against a 100k-message store.
    return (
        "group_id = ? OR (sender = ? AND group_id IS NULL) OR (recipient = ? AND group_id IS NULL)",
        [recipient, recipient, recipient],
    )


def get_conversation(
    recipient: str, limit: int = 50, offset: int = 0, since: datetime | None = None,
    own_number: str = "",
) -> list[Message]:
    """Get message history with a contact (by number) or group (by group_id)."""
    init_db()
    with _db() as conn:
        where, params = _conversation_where(recipient, own_number)
        since_clause = ""
        if since:
            since_clause = "AND timestamp >= ?"
            params.append(int(since.timestamp() * 1000))
        params.extend([limit, offset])
        rows = conn.execute(
            f"""SELECT * FROM messages
               WHERE ({where})
               {since_clause}
               ORDER BY timestamp DESC LIMIT ? OFFSET ?""",
            params,
        ).fetchall()
        return _rows_to_messages(conn, list(reversed(rows)))


def _safe_fts_query(query: str) -> str:
    """Escape FTS5 special characters so plain-text searches never error."""
    tokens = query.split()
    return " ".join(f'"{t.replace(chr(34), "")}"' for t in tokens if t)


def search_messages(
    query: str, limit: int = 50, offset: int = 0, sender: str | None = None,
    since: datetime | None = None, until: datetime | None = None,
) -> list[Message]:
    """Full-text search across all stored messages. Falls back to LIKE on FTS error.

    sender: if given, restrict results to messages from this phone number.
    since / until: restrict to messages with since <= timestamp < until.
    offset: skip this many results (for pagination).
    """
    if not query or not query.strip():
        return []
    init_db()
    with _db() as conn:
        filters: list[str] = []
        filter_args: list = []
        if sender:
            filters.append("sender = ?")
            filter_args.append(sender)
        if since:
            filters.append("timestamp >= ?")
            filter_args.append(int(since.timestamp() * 1000))
        if until:
            filters.append("timestamp < ?")
            filter_args.append(int(until.timestamp() * 1000))
        fts_filter_clause  = "".join(f" AND m.{f}" for f in filters)
        like_filter_clause = "".join(f" AND {f}" for f in filters)
        try:
            rows = conn.execute(
                f"""SELECT m.* FROM messages m
                   JOIN messages_fts f ON m.rowid = f.rowid
                   WHERE messages_fts MATCH ?
                   {fts_filter_clause}
                   ORDER BY m.timestamp DESC LIMIT ? OFFSET ?""",
                [_safe_fts_query(query)] + filter_args + [limit, offset],
            ).fetchall()
        except Exception:
            # Escape LIKE wildcards so literal % and _ in query don't over-match
            like_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = conn.execute(
                f"SELECT * FROM messages WHERE body LIKE ? ESCAPE '\\' {like_filter_clause}"
                " ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                [f"%{like_query}%"] + filter_args + [limit, offset],
            ).fetchall()
        return _rows_to_messages(conn, rows)


def get_unread_messages(own_number: str = "", limit: int = 50) -> list[Message]:
    """Return stored messages not yet marked read (received, not sent)."""
    init_db()
    with _db() as conn:
        rows = conn.execute(
            """SELECT * FROM messages
               WHERE is_read = 0 AND sender != ?
               ORDER BY timestamp DESC LIMIT ?""",
            (own_number, limit),
        ).fetchall()
        return _rows_to_messages(conn, list(reversed(rows)))


def get_message_body(timestamp_ms: int, sender: str) -> str | None:
    """Body of the stored message sent by *sender* at *timestamp_ms*, or None."""
    init_db()
    with _db() as conn:
        row = conn.execute(
            "SELECT body FROM messages WHERE timestamp = ? AND sender = ? LIMIT 1",
            (timestamp_ms, sender),
        ).fetchone()
    return row["body"] if row else None


def update_message_body(
    target_timestamp_ms: int, new_body: str, sender: str | list[str | None] | None = None,
    edited_at: int = 0,
) -> bool:
    """Update a stored message's body after an edit. Also syncs FTS index. True if it was found.

    sender: the author's identifier(s); restricts the update to that author, preventing
    accidental collision when two messages have the same millisecond timestamp.
    edited_at: when the edit was made; one older than the last applied changes nothing.
    """
    senders = [s for s in (sender if isinstance(sender, list) else [sender]) if s]
    init_db()
    with _db(immediate=True) as conn:
        if senders:
            row = conn.execute(
                "SELECT rowid, id, sender, body, extras FROM messages"
                f" WHERE timestamp = ? AND sender IN ({','.join('?' * len(senders))})",
                (target_timestamp_ms, *senders),
            ).fetchone()
        else:
            # No sender to disambiguate: only proceed if exactly one message shares
            # this millisecond timestamp. Two candidates means we can't tell which
            # one the edit applies to — updating an arbitrary row could silently
            # overwrite an unrelated message, so skip rather than guess.
            rows = conn.execute(
                "SELECT rowid, id, sender, body, extras FROM messages WHERE timestamp = ? LIMIT 2",
                (target_timestamp_ms,),
            ).fetchall()
            row = rows[0] if len(rows) == 1 else None
        if not row:
            return False
        extras = json.loads(row["extras"]) if row["extras"] else {}
        if edited_at:
            if extras.get("edited_at", 0) > edited_at:
                return True
            conn.execute("UPDATE messages SET extras = ? WHERE id = ?",
                         (json.dumps(extras | {"edited_at": edited_at}), row["id"]))
        conn.execute("UPDATE messages SET body = ? WHERE id = ?", (new_body, row["id"]))
        # Sync FTS: remove stale entry, insert updated
        conn.execute(
            "INSERT INTO messages_fts(messages_fts, rowid, id, body, sender) VALUES ('delete', ?, ?, ?, ?)",
            (row["rowid"], row["id"], row["body"], row["sender"]),
        )
        conn.execute(
            "INSERT INTO messages_fts(rowid, id, body, sender) VALUES (?, ?, ?, ?)",
            (row["rowid"], row["id"], new_body, row["sender"]),
        )
    return True


def _tombstone_key(timestamp_ms: int, sender: str) -> str:
    return f"tombstone:{timestamp_ms}:{sender}"


def mark_deleted(target_timestamp_ms: int | None, senders: list, flag: dict) -> bool:
    """Merge *flag* into the extras of the message (timestamp, any of *senders*).

    Used for incoming remote/admin deletes. The body is left intact on purpose
    (see SignalClient._apply_delete). Returns True if a message was flagged; if it is not
    stored (yet), the flag is remembered and set when it is.
    """
    senders = [s for s in senders if s]
    if not target_timestamp_ms or not senders:
        return False
    init_db()
    with _db(immediate=True) as conn:
        ph = ",".join("?" * len(senders))
        row = conn.execute(
            f"SELECT id, extras FROM messages WHERE timestamp = ? AND sender IN ({ph})",
            [target_timestamp_ms, *senders],
        ).fetchone()
        if not row:
            conn.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                             [(_tombstone_key(target_timestamp_ms, s), json.dumps(flag)) for s in senders])
            return False
        extras = json.loads(row["extras"]) if row["extras"] else {}
        conn.execute(
            "UPDATE messages SET extras = ? WHERE id = ?",
            (json.dumps(extras | flag), row["id"]),
        )
    return True


_SQLITE_MAX_VARS = 500  # well under SQLite's 999-variable limit


def _chunked(lst: list, size: int):
    """Yield successive chunks of `size` from `lst`."""
    for i in range(0, len(lst), size):
        yield lst[i : i + size]


def mark_as_read(message_ids: list[str]) -> None:
    """Mark specific messages as read in the store."""
    if not message_ids:
        return
    init_db()
    with _db() as conn:
        for chunk in _chunked(message_ids, _SQLITE_MAX_VARS):
            placeholders = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE messages SET is_read = 1 WHERE id IN ({placeholders})",
                chunk,
            )


def mark_as_unread(message_ids: list[str]) -> None:
    """Mark specific messages as unread in the store."""
    if not message_ids:
        return
    init_db()
    with _db() as conn:
        for chunk in _chunked(message_ids, _SQLITE_MAX_VARS):
            placeholders = ",".join("?" * len(chunk))
            conn.execute(
                f"UPDATE messages SET is_read = 0 WHERE id IN ({placeholders})",
                chunk,
            )


def list_conversations(own_number: str = "") -> list[dict]:
    """Return all distinct conversations ordered by most recent message.

    Uses a single CTE + window function so the messages table is scanned once,
    replacing the previous two-query approach.
    """
    init_db()
    with _db() as conn:
        rows = conn.execute(
            """WITH numbered AS (
                   SELECT *,
                       COALESCE(group_id,
                           CASE WHEN sender = ? THEN recipient ELSE sender END
                       ) AS conv_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY COALESCE(group_id,
                               CASE WHEN sender = ? THEN recipient ELSE sender END
                           )
                           ORDER BY timestamp DESC
                       ) AS rn
                   FROM messages
                   WHERE COALESCE(group_id,
                       CASE WHEN sender = ? THEN recipient ELSE sender END
                   ) IS NOT NULL
               )
               SELECT
                   conv_id AS id,
                   CASE WHEN MAX(group_id) IS NOT NULL THEN 'group' ELSE 'direct' END AS type,
                   MAX(timestamp) AS last_message_at,
                   COUNT(*) AS message_count,
                   SUM(CASE WHEN is_read = 0 AND sender != ? THEN 1 ELSE 0 END) AS unread_count,
                   MAX(CASE WHEN rn = 1 THEN body END) AS last_message
               FROM numbered
               GROUP BY conv_id
               ORDER BY last_message_at DESC""",
            (own_number, own_number, own_number, own_number),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "type": r["type"],
                "last_message_at": datetime.fromtimestamp(r["last_message_at"] / 1000).isoformat(),
                "message_count": r["message_count"],
                "unread_count": r["unread_count"] or 0,
                "last_message": r["last_message"] or "",
            }
            for r in rows
        ]


def count_conversation(
    recipient: str, since: datetime | None = None, own_number: str = ""
) -> int:
    """Return total message count matching get_conversation's filter — used for has_more."""
    init_db()
    with _db() as conn:
        where, params = _conversation_where(recipient, own_number)
        since_clause = ""
        if since:
            since_clause = "AND timestamp >= ?"
            params.append(int(since.timestamp() * 1000))
        row = conn.execute(
            f"""SELECT COUNT(*) FROM messages
               WHERE ({where})
               {since_clause}""",
            params,
        ).fetchone()
        return row[0] if row else 0


def clear_store() -> int:
    """Delete ALL locally stored messages and attachments. Returns count deleted."""
    init_db()
    with _db(immediate=True) as conn:
        count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        if count == 0:  # "everything" still covers the copies; the sync marks stay
            _remove_side_copies()
            _count_deletion(conn)
            return 0
        _after_user_delete(conn)
        conn.execute("DELETE FROM attachments")
        conn.execute("DELETE FROM messages")
        # Rebuild FTS index (content table is now empty)
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    return count


def delete_conversation_messages(recipient: str, own_number: str = "") -> int:
    """Delete all locally stored messages for one contact or group. Returns count deleted."""
    init_db()
    _where, params = _conversation_where(recipient, own_number)
    params = tuple(params)
    with _db(immediate=True) as conn:
        count = conn.execute(f"SELECT COUNT(*) FROM messages WHERE {_where}", params).fetchone()[0]
        if count == 0:
            _drop_set_aside(conn, lambda line: _in_conversation(line, recipient, own_number))
            return 0
        _after_user_delete(conn)
        conn.execute(
            f"DELETE FROM attachments WHERE message_id IN (SELECT id FROM messages WHERE {_where})",
            params,
        )
        conn.execute(f"DELETE FROM messages WHERE {_where}", params)
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    return count


def get_messages_for_export(
    recipient: str | None = None,
    since: datetime | None = None,
    own_number: str = "",
) -> list[Message]:
    """Return Message objects matching the given filters (used by the client for enriched export)."""
    init_db()
    with _db() as conn:
        params: list = []
        clauses: list[str] = []
        if recipient:
            where, where_params = _conversation_where(recipient, own_number)
            clauses.append(f"({where})")
            params.extend(where_params)
        if since:
            clauses.append("timestamp >= ?")
            params.append(int(since.timestamp() * 1000))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM messages {where} ORDER BY timestamp ASC",
            params,
        ).fetchall()
        return _rows_to_messages(conn, rows)


def export_messages(
    fmt: str = "json",
    recipient: str | None = None,
    since: datetime | None = None,
    enriched: list[dict] | None = None,
) -> str:
    """Serialise messages as JSON or CSV text.

    If *enriched* is provided (pre-resolved dicts from the client layer), those
    are serialised directly.  Otherwise messages are fetched without name resolution.
    """
    if enriched is not None:
        messages_data = enriched
    else:
        messages_data = [
            {
                "id": m.id,
                "timestamp": m.timestamp.isoformat(),
                "sender": m.sender,
                "recipient": m.recipient,
                "group_id": m.group_id,
                "body": m.body,
                "quote_id": m.quote_id,
                "is_read": m.is_read,
                "attachments": [
                    {
                        "content_type": a.content_type,
                        "filename": a.filename,
                        "local_path": a.local_path,
                        "size": a.size,
                    }
                    for a in m.attachments
                ],
            } | m.extras
            for m in get_messages_for_export(recipient, since)
        ]

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["id", "timestamp", "sender", "sender_name", "recipient", "group_id", "group_name", "body", "quote_id", "is_read"])
        for m in messages_data:
            writer.writerow([
                m.get("id", ""),
                m.get("timestamp", ""),
                m.get("sender", ""),
                m.get("sender_name") or m.get("sender", ""),
                m.get("recipient") or "",
                m.get("group_id") or "",
                m.get("group_name") or "",
                m.get("body", ""),
                m.get("quote_id") or "",
                int(m.get("is_read", False)),
            ])
        return buf.getvalue()

    return json.dumps(messages_data, indent=2)


def prune_old_messages(days: int = 180) -> int:
    """Delete messages older than *days* days. Returns count deleted.

    FTS and attachments are cleaned up too.  Default is 180 days (6 months).
    Uses subqueries instead of IN (?, ?, ...) to avoid SQLite's variable limit.
    """
    if days <= 0:
        raise ValueError("days must be a positive integer")
    init_db()
    cutoff_ms = int((datetime.now().timestamp() - days * 86400) * 1000)
    with _db(immediate=True) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE timestamp < ?", (cutoff_ms,)
        ).fetchone()[0]
        if count == 0:
            _drop_set_aside(conn, lambda line: _older_than(line, cutoff_ms))
            return 0
        _after_user_delete(conn)
        conn.execute(
            "DELETE FROM attachments WHERE message_id IN (SELECT id FROM messages WHERE timestamp < ?)",
            (cutoff_ms,),
        )
        conn.execute("DELETE FROM messages WHERE timestamp < ?", (cutoff_ms,))
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    return count


def get_stats(own_number: str = "") -> dict:
    init_db()
    with _db() as conn:
        # Single scan: total, unread (not sent by us), oldest, newest
        row = conn.execute(
            """SELECT
                   COUNT(*) AS total,
                   COUNT(CASE WHEN is_read = 0 AND sender != ? THEN 1 END) AS unread,
                   MIN(timestamp) AS oldest,
                   MAX(timestamp) AS newest
               FROM messages""",
            (own_number,),
        ).fetchone()
        db_size = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    return {
        "total_messages": row["total"],
        "unread_messages": row["unread"],
        "db_size_bytes": db_size,
        "oldest": datetime.fromtimestamp(row["oldest"] / 1000).isoformat() if row["oldest"] else None,
        "newest": datetime.fromtimestamp(row["newest"] / 1000).isoformat() if row["newest"] else None,
    }


def _rows_to_messages(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[Message]:
    """Convert a batch of message rows to Message objects without N+1 queries.

    Attachment lookup is chunked to stay under SQLite's variable limit so that
    export_messages() with thousands of rows never raises OperationalError.
    """
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    att_rows: list[sqlite3.Row] = []
    for chunk in _chunked(ids, _SQLITE_MAX_VARS):
        ph = ",".join("?" * len(chunk))
        att_rows.extend(
            conn.execute(
                f"SELECT * FROM attachments WHERE message_id IN ({ph})", chunk
            ).fetchall()
        )
    # Group attachments by message_id
    att_map: dict[str, list[Attachment]] = {}
    for a in att_rows:
        att_map.setdefault(a["message_id"], []).append(
            Attachment(
                content_type=a["content_type"],
                filename=a["filename"],
                local_path=a["local_path"],
                size=a["size"],
            )
        )
    cols = rows[0].keys()
    has_recipient = "recipient" in cols
    has_extras = "extras" in cols
    extras = [json.loads(r["extras"]) if has_extras and r["extras"] else {} for r in rows]
    return [
        Message(
            id=r["id"],
            sender=r["sender"],
            recipient=r["recipient"] if has_recipient else None,
            body=r["body"],
            timestamp=datetime.fromtimestamp(r["timestamp"] / 1000),
            group_id=r["group_id"],
            quote_id=r["quote_id"],
            is_read=bool(r["is_read"]),
            attachments=att_map.get(r["id"], []),
            expires_in_seconds=extra.get("expires_in_seconds"),
            extras=extra,
        )
        for r, extra in zip(rows, extras)
    ]


# ── conversation name store ───────────────────────────────────────────────────

def save_conversation(conv_id: str, name: str, conv_type: str = "direct") -> None:
    """Upsert a conversation's display name."""
    if not conv_id or not name:
        return
    init_db()
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO conversations (id, name, type) VALUES (?, ?, ?)",
            (conv_id, name, conv_type),
        )


def get_conversation_names(conv_type: str | None = None) -> dict[str, str]:
    """Return {conversation_id: display_name} for known conversations.

    conv_type: filter to 'direct' or 'group'; None returns both.
    """
    init_db()
    with _db() as conn:
        if conv_type:
            rows = conn.execute(
                "SELECT id, name FROM conversations WHERE type = ?", (conv_type,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT id, name FROM conversations").fetchall()
        return {r["id"]: r["name"] for r in rows}


# ── scheduled messages ───────────────────────────────────────────────────────

def add_scheduled_message(
    message: str,
    send_at: datetime,
    recipient: str | None = None,
    group_id: str | None = None,
) -> int:
    """Schedule a message to be sent at *send_at*. Returns the new row id."""
    if not recipient and not group_id:
        raise ValueError("Either recipient or group_id is required")
    init_db()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO scheduled_messages (recipient, group_id, message, send_at) VALUES (?,?,?,?)",
            (recipient, group_id, message, send_at.isoformat()),
        )
        return cur.lastrowid


def get_pending_scheduled(now: datetime | None = None) -> list[dict]:
    """Return scheduled messages that are due (send_at <= now) and still pending."""
    init_db()
    cutoff = (now or datetime.now()).isoformat()
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduled_messages WHERE status = 'pending' AND send_at <= ? ORDER BY send_at ASC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]


def list_scheduled_messages(include_done: bool = False) -> list[dict]:
    """Return scheduled messages not yet finished, optionally also sent/cancelled/failed ones."""
    init_db()
    with _db() as conn:
        if include_done:
            rows = conn.execute(
                "SELECT * FROM scheduled_messages ORDER BY send_at ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM scheduled_messages WHERE status IN ('pending', 'sending')"
                " ORDER BY send_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]


# Far longer than any send can take, so an older claim belongs to a process that died.
_STALE_CLAIM_SECONDS = 15 * 60


def claim_scheduled_message(row_id: int) -> bool:
    """Take a pending job for sending (pending -> sending). False if it is no longer pending.

    The conditional UPDATE is atomic, so only one process can ever send a given job.
    """
    init_db()
    with _db() as conn:
        cur = conn.execute(
            "UPDATE scheduled_messages SET status = 'sending', claimed_at = ?"
            " WHERE id = ? AND status = 'pending'",
            (int(time.time()), row_id),
        )
        return cur.rowcount == 1


def release_scheduled_claim(row_id: int) -> None:
    """Give a claimed job back (sending -> pending). Only for a send that never left this machine."""
    init_db()
    with _db() as conn:
        conn.execute("UPDATE scheduled_messages SET status = 'pending', claimed_at = NULL"
                     " WHERE id = ? AND status = 'sending'", (row_id,))


def fail_stale_scheduled_claims(skip_ids=()) -> list[dict]:
    """Mark jobs whose sender died mid-send as failed. Returns [{"id", "error"}] for them.

    They never go back to pending: the dead process may have sent the message before it
    could record that, so a retry could deliver it twice. skip_ids: jobs this process knows
    were sent (only the record of it failed); they are left alone.
    """
    init_db()
    cutoff = int(time.time()) - _STALE_CLAIM_SECONDS
    error = ("Interrupted while sending: the message may have been sent. Check the conversation "
             "before scheduling it again.")
    stale = "status = 'sending' AND COALESCE(claimed_at, 0) < ?"
    failed = []
    with _db() as conn:
        ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM scheduled_messages WHERE {stale}", (cutoff,)) if r["id"] not in skip_ids]
        for row_id in ids:
            cur = conn.execute(
                "UPDATE scheduled_messages SET status = 'failed', error = ?"
                f" WHERE id = ? AND {stale}",
                (error, row_id, cutoff),
            )
            if cur.rowcount == 1:
                failed.append({"id": row_id, "error": error})
    return failed


def mark_scheduled_sent(row_id: int) -> None:
    init_db()
    with _db() as conn:
        conn.execute(
            "UPDATE scheduled_messages SET status = 'sent', error = NULL WHERE id = ?", (row_id,)
        )


def mark_scheduled_failed(row_id: int, error: str) -> None:
    init_db()
    with _db() as conn:
        conn.execute(
            "UPDATE scheduled_messages SET status = 'failed', error = ? WHERE id = ?",
            (error, row_id),
        )


def cancel_scheduled_message(row_id: int) -> bool:
    """Cancel a pending scheduled message. Returns True if it was pending, False otherwise."""
    init_db()
    with _db() as conn:
        cur = conn.execute(
            "UPDATE scheduled_messages SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
            (row_id,),
        )
        return cur.rowcount > 0


# ── poll votes ───────────────────────────────────────────────────────────────

def get_and_increment_vote_count(poll_author: str, poll_timestamp: int) -> int:
    """Return the next vote-count for a poll (1 on first vote, +1 each re-vote)."""
    init_db()
    with _db(immediate=True) as conn:
        row = conn.execute(
            "SELECT vote_count FROM poll_votes WHERE poll_author = ? AND poll_timestamp = ?",
            (poll_author, poll_timestamp),
        ).fetchone()
        next_count = (row["vote_count"] + 1) if row else 1
        conn.execute(
            "INSERT INTO poll_votes (poll_author, poll_timestamp, vote_count) VALUES (?, ?, ?)"
            " ON CONFLICT (poll_author, poll_timestamp) DO UPDATE SET vote_count = excluded.vote_count",
            (poll_author, poll_timestamp, next_count),
        )
        return next_count


# ── meta key-value store ───────────────────────────────────────────────────────

def get_meta(key: str) -> str | None:
    """Return a stored metadata value, or None if not set."""
    init_db()
    with _db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_meta(key: str, value: str) -> None:
    """Persist a metadata key-value pair (upsert)."""
    init_db()
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, value),
        )


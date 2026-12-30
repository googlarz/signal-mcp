"""One row per message: what a second copy adds is kept, what is a different message stays apart."""

import shutil
from datetime import datetime

import pytest

import signal_mcp.client as client_mod
import signal_mcp.config as config
from signal_mcp import store
from signal_mcp.client import SignalClient
from signal_mcp.models import Attachment, Message

OWN, ALICE = "+15550000000", "+15550000001"
UUID = "0d5a1f2e-1111-4222-8333-944455556666"
GROUP = "Z3JvdXA="
TS = 1_700_000_000_000


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "merge.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    yield
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


def message(body, sender=ALICE, recipient=None, group=GROUP, ts=TS, attachments=(), id=None):
    return Message(id=id or str(ts), sender=sender, recipient=recipient, group_id=group, body=body,
                   timestamp=datetime.fromtimestamp(ts / 1000), attachments=list(attachments))


def rows():
    return store.get_messages_for_export()


# ── attachments ──────────────────────────────────────────────────────────────

@pytest.fixture
def files(tmp_path, monkeypatch):
    received, kept = tmp_path / "signal-cli", tmp_path / "attachments"
    received.mkdir()
    (received / "a1.jpg").write_bytes(b"one")
    (received / "a2.jpg").write_bytes(b"two")
    monkeypatch.setattr(client_mod, "SIGNAL_CLI_ATTACHMENTS_DIR", received)
    monkeypatch.setattr(config, "ATTACHMENT_DIR", kept)
    copies = []
    real = shutil.copy2
    monkeypatch.setattr(client_mod.shutil, "copy2", lambda a, b: (copies.append(a.name), real(a, b))[1])
    return kept, copies


def with_files(*ids):
    return {"envelope": {"source": ALICE, "timestamp": TS, "dataMessage": {
        "timestamp": TS, "message": "look", "groupInfo": {"groupId": GROUP},
        "attachments": [{"id": i, "contentType": "image/jpeg", "size": 3} for i in ids]}}}


def test_a_live_copy_gives_the_imported_row_its_attachments(files):
    kept, _ = files
    store.save_message(message("look", sender=UUID), OWN)  # Signal Desktop's import: no files
    assert SignalClient(account=OWN)._handle_envelope(with_files("a1.jpg", "a2.jpg")) is None
    (row,) = rows()
    assert sorted(a.local_path for a in row.attachments) == [str(kept / "a1.jpg"), str(kept / "a2.jpg")]
    assert sorted(p.name for p in kept.iterdir()) == ["a1.jpg", "a2.jpg"]


def test_a_repeated_envelope_copies_and_records_nothing_again(files):
    _, copies = files
    client = SignalClient(account=OWN)
    assert client._handle_envelope(with_files("a1.jpg"))
    assert client._handle_envelope(with_files("a1.jpg")) is None
    assert copies == ["a1.jpg"] and len(rows()[0].attachments) == 1


def test_a_file_that_could_not_be_copied_is_filled_in_by_the_next_copy(files):
    kept, _ = files
    client = SignalClient(account=OWN)
    source = client_mod.SIGNAL_CLI_ATTACHMENTS_DIR / "a1.jpg"
    source.rename(source.with_name("later"))
    client._handle_envelope(with_files("a1.jpg"))
    source.with_name("later").rename(source)
    client._handle_envelope(with_files("a1.jpg"))
    (attachment,) = rows()[0].attachments
    assert attachment.local_path == str(kept / "a1.jpg")


# ── same millisecond, authors named differently ──────────────────────────────

@pytest.mark.parametrize("group, to", [(GROUP, (None, None)), (None, (ALICE, UUID))], ids=["group", "direct"])
def test_different_texts_of_one_millisecond_are_two_messages(group, to):
    sender = (ALICE, UUID) if group else (OWN, OWN)
    assert store.save_message(message("first", sender=sender[0], recipient=to[0], group=group), OWN)
    assert store.save_message(message("second", sender=sender[1], recipient=to[1], group=group), OWN)
    assert sorted(m.body for m in rows()) == ["first", "second"]


@pytest.mark.parametrize("live, imported", [
    ("see you", "see you"),
    ("see you \n", "see  you"),
    ("hi \ufffc, look", "hi \ufffc, look"),
    ("caf\u00e9", "cafe\u0301"),
    ("", "an imported text"),
    ("a text", ""),
    ("x" * 2000, "x" * 5000),  # Signal cuts a long message's body and attaches the whole text
], ids=["equal", "whitespace", "mention", "unicode-form", "no-live-text", "no-imported-text", "long"])
def test_live_and_imported_copies_of_one_message_still_merge(live, imported):
    assert store.save_message(message(live), OWN)
    assert not store.save_message(message(imported, sender=UUID), OWN)
    assert len(rows()) == 1


def test_one_author_named_the_same_way_is_one_message_whatever_the_text():
    """An edit: Signal Desktop holds the new text, the live capture the old one."""
    assert store.save_message(message("before the edit"), OWN)
    assert not store.save_message(message("after the edit"), OWN)


# ── the 1.45.0 migration ─────────────────────────────────────────────────────

def test_merging_twins_keeps_both_files_of_one_name_and_type():
    def photo(path):
        return Attachment(content_type="image/jpeg", filename="photo.jpg", local_path=path)

    store.save_message(message("hi", sender=OWN, recipient=ALICE, group=None, id="sent_x",
                               attachments=[photo("/a/1.jpg"), photo(None)]), OWN)
    with store._db(immediate=True) as conn:  # as an older version stored the second copy
        conn.execute("INSERT INTO messages (id, sender, recipient, body, timestamp, is_read)"
                     " VALUES (?,?,?,?,?,1)", (str(TS), OWN, ALICE, "hi", TS))
        conn.execute("INSERT INTO attachments (message_id, content_type, filename, local_path)"
                     " VALUES (?, 'image/jpeg', 'photo.jpg', '/a/2.jpg')", (str(TS),))
        conn.execute("PRAGMA user_version = 0")
    store._initialized_paths.clear()
    store.init_db()
    (row,) = rows()
    assert sorted(a.local_path for a in row.attachments) == ["/a/1.jpg", "/a/2.jpg"]


# ── a delete that removes nothing ────────────────────────────────────────────

NOTHING = {
    "clear": lambda: store.clear_store(),
    "conversation": lambda: store.delete_conversation_messages("+15550000009"),
    "prune": lambda: store.prune_old_messages(days=100_000),
}


@pytest.mark.parametrize("delete", sorted(NOTHING))
def test_a_delete_that_removes_nothing_touches_nothing(delete):
    if delete != "clear":
        store.save_message(message("stays"), OWN)
    store.set_meta("desktop_last_received", "5")
    backup = store._backup_path()
    backup.write_text("copy")
    config.FAILED_ENVELOPES_FILE.write_text("{}\n")
    assert NOTHING[delete]() == 0
    assert backup.exists() and config.FAILED_ENVELOPES_FILE.exists()
    assert store.get_meta("desktop_deleted_at") is None and store.get_meta("desktop_delete_floor") is None

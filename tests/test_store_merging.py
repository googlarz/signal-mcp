"""One row per message: what a second copy adds is kept, what is a different message stays apart."""

import json
import shutil
import threading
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


def with_files(*ids, text="look", number=ALICE, uuid=UUID):
    who = {"source": number or uuid, "sourceNumber": number, "sourceUuid": uuid}
    return {"envelope": {**{k: v for k, v in who.items() if v}, "timestamp": TS, "dataMessage": {
        "timestamp": TS, "message": text, "groupInfo": {"groupId": GROUP},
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


# ── a file goes only to a row that is certainly its sender's ────────────────

OTHER_UUID = "9d5a1f2e-1111-4222-8333-944455556666"


@pytest.mark.parametrize("text", ["", "look"])
@pytest.mark.parametrize("desktop_first", [True, False], ids=["desktop-first", "live-first"])
def test_the_live_and_desktop_copies_of_a_photo_stay_one_row(files, desktop_first, text):
    client = SignalClient(account=OWN)
    steps = [lambda: store.save_message(message(text, sender=UUID), OWN),  # Desktop knows no files
             lambda: client._handle_envelope(with_files("a1.jpg", text=text))]
    for step in steps if desktop_first else steps[::-1]:
        step()
    (row,) = rows()
    assert len(row.attachments) == 1


def test_someone_elses_photo_of_the_same_millisecond_gets_its_own_row(files):
    store.save_message(message("", sender=OTHER_UUID), OWN)
    assert SignalClient(account=OWN)._handle_envelope(with_files("a1.jpg", text=""))
    by_sender = {m.sender: m.attachments for m in rows()}
    assert by_sender[OTHER_UUID] == [] and len(by_sender[ALICE]) == 1


@pytest.mark.parametrize("text", ["", "look"])
def test_an_author_that_cannot_be_checked_gets_no_file_added_to_their_row(files, text):
    store.save_message(message(text, sender=UUID), OWN)
    SignalClient(account=OWN)._handle_envelope(with_files("a1.jpg", text=text, uuid=None))
    assert next(m for m in rows() if m.sender == UUID).attachments == []
    assert len(rows()) == (1 if text else 2)  # the same text is one message; an empty one proves nothing


def test_a_repeat_of_the_photo_that_got_its_own_row_adds_no_third_one(files):
    client = SignalClient(account=OWN)
    store.save_message(message("", sender=UUID), OWN)
    client._handle_envelope(with_files("a1.jpg", text="", uuid=None))
    assert client._handle_envelope(with_files("a1.jpg", text="", uuid=None)) is None
    assert len(rows()) == 2


def test_a_known_number_tells_a_different_uuid_apart_in_a_later_import(files):
    client = SignalClient(account=OWN)
    client._handle_envelope(with_files("a1.jpg", text=""))
    assert store.save_message(message("", sender=OTHER_UUID), OWN)
    assert len(rows()) == 2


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


@pytest.mark.parametrize("delete", ["conversation", "prune"])
def test_a_delete_that_removes_nothing_keeps_the_copy_and_the_sync_marks(delete):
    store.save_message(message("stays"), OWN)
    store.set_meta("desktop_last_received", "5")
    backup = store._backup_path()
    backup.write_text("copy")
    config.FAILED_ENVELOPES_FILE.write_text("{}\n")
    assert NOTHING[delete]() == 0
    assert backup.exists() and config.FAILED_ENVELOPES_FILE.exists()
    assert store.get_meta("desktop_deleted_at") is None and store.get_meta("desktop_delete_floor") is None


def test_clearing_an_empty_store_still_removes_the_copies():
    store.set_meta("desktop_last_received", "5")
    backup = store._backup_path()
    store.init_db()
    backup.write_text("copy")
    config.FAILED_ENVELOPES_FILE.write_text("{}\n")
    assert store.clear_store() == 0
    assert not backup.exists() and not config.FAILED_ENVELOPES_FILE.exists()
    assert store.get_meta("desktop_deleted_at") is None


# ── set-aside envelopes of what a delete covers ──────────────────────────────

def incoming(text, source=ALICE, group=None, ts=TS):
    data = {"timestamp": ts, "message": text} | ({"groupInfo": {"groupId": group}} if group else {})
    return json.dumps({"envelope": {"source": source, "timestamp": ts, "dataMessage": data}})


def sent(text, to, ts=TS):
    return json.dumps({"envelope": {"source": OWN, "timestamp": ts, "syncMessage": {
        "sentMessage": {"timestamp": ts, "destination": to, "message": text}}}})


def set_aside(*lines):
    store.init_db()
    config.FAILED_ENVELOPES_FILE.write_text("".join(line + "\n" for line in lines))


def left():
    path = config.FAILED_ENVELOPES_FILE
    return path.read_text().splitlines() if path.exists() else []


OTHER = "+15550000002"


def test_deleting_a_conversation_without_rows_still_drops_its_set_aside_envelopes():
    keep = [incoming("another", source=OTHER), incoming("in a group", group=GROUP), sent("to another", OTHER)]
    set_aside(incoming("secret"), sent("secret too", ALICE), '{"envelope": {"source": "%s", "cut' % ALICE, *keep)
    assert store.delete_conversation_messages(ALICE, OWN) == 0
    assert left() == keep


def test_deleting_a_group_without_rows_drops_only_its_envelopes():
    keep = [incoming("direct")]
    set_aside(incoming("in the group", group=GROUP), *keep)
    store.delete_conversation_messages(GROUP, OWN)
    assert left() == keep


def test_pruning_without_rows_still_drops_old_set_aside_envelopes():
    new = incoming("new", ts=int(datetime.now().timestamp() * 1000))
    set_aside(incoming("old"), new)
    assert store.prune_old_messages(days=30) == 0
    assert left() == [new]


# ── who is who is forgotten with the messages ────────────────────────────────

def aliases():
    with store._db() as conn:
        return sorted(r[0] for r in conn.execute("SELECT value FROM meta WHERE substr(key, 1, 6) = 'alias:'"))


@pytest.mark.parametrize("with_rows", [True, False])
def test_clearing_forgets_every_number_and_uuid_pair(with_rows):
    if with_rows:
        store.save_message(message("x"), OWN)
    store.save_alias(ALICE, UUID)
    store.clear_store()
    assert aliases() == []


@pytest.mark.parametrize("with_rows", [True, False])
@pytest.mark.parametrize("name", [ALICE, UUID])
def test_deleting_a_conversation_forgets_only_that_contacts_pair(with_rows, name):
    if with_rows:
        store.save_message(message("x", sender=name, group=None), OWN)
    store.save_alias(ALICE, UUID)
    store.save_alias(OTHER, OTHER_UUID)
    store.delete_conversation_messages(name, OWN)
    assert aliases() == [OTHER]


# ── files need a certain conversation too ────────────────────────────────────

@pytest.mark.parametrize("certain", [True, False])
def test_files_need_the_recipient_to_be_certain_as_well_as_the_sender(certain):
    store.save_message(message("same text", sender=OWN, recipient=UUID, group=None), OWN)
    if certain:
        store.save_alias(ALICE, UUID)
    photo = Attachment(content_type="image/jpeg", filename="p.jpg", local_path="/a/p.jpg")
    store.save_message(message("same text", sender=OWN, recipient=ALICE, group=None, attachments=[photo]), OWN)
    (row,) = rows()
    assert len(row.attachments) == (1 if certain else 0)


# ── the set-aside file has its own lock ──────────────────────────────────────

@pytest.mark.parametrize("delete", [
    lambda: store.clear_store(),
    lambda: store.delete_conversation_messages(ALICE, OWN),
    lambda: store.prune_old_messages(days=1),
], ids=["clear", "conversation", "prune"])
def test_deleting_waits_for_whoever_holds_the_set_aside_file(delete):
    set_aside(incoming("old"))
    store.save_message(message("x", group=None), OWN)
    done = threading.Event()
    with store.failed_envelopes_lock():
        thread = threading.Thread(target=lambda: (delete(), done.set()))
        thread.start()
        assert not done.wait(0.3)
    assert done.wait(10)
    thread.join()

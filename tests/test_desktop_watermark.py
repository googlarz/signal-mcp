"""The sync cursor follows the order messages reached Signal Desktop, not the sender's clock.

Signal Desktop's received_at is not a time: it is a counter, seeded once with the clock and then
raised by one per message (ts/util/incrementMessageCounter), so it falls ever further behind it.
"""

import json
import shutil
import sqlite3
import time

import pytest

from signal_mcp import desktop, store

OWN, ALICE = "+15550000000", "+15550000001"
NOW = int(time.time() * 1000)
DAY = 86_400_000
COUNTER = NOW - 400 * DAY  # where a year-old install's counter is


@pytest.fixture
def signal_desktop(tmp_path, monkeypatch):
    """A synthetic Signal Desktop database; call add() for each message in order of arrival."""
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "store.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    source = tmp_path / "desktop.db"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, e164 TEXT, groupId TEXT)")
        conn.execute("INSERT INTO conversations VALUES ('c1', ?, NULL)", (ALICE,))
        conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, conversationId TEXT, type TEXT, body TEXT,"
                     " sent_at INTEGER, received_at INTEGER, source TEXT, hasAttachments INTEGER,"
                     " expireTimer INTEGER, expirationStartTimestamp INTEGER, json TEXT)")
    for name, content in (("SIGNAL_DB", b"x"), ("SIGNAL_CONFIG", json.dumps({"encryptedKey": "00"}).encode())):
        path = tmp_path / name
        path.write_bytes(content)
        monkeypatch.setattr(desktop, name, path)
    monkeypatch.setattr(desktop, "_get_db_key_hex", lambda key: "aa")
    monkeypatch.setattr(desktop, "_decrypt_db_to_temp",
                        lambda key, path: shutil.copy(source, tmp_path / "plain.db") and tmp_path / "plain.db")
    monkeypatch.setattr(desktop, "detect_account", lambda: OWN)
    arrived = []

    def add(body, sent_at, *, timer=None, started=None, extra_json=None, received_at=None):
        arrived.append(body)
        with sqlite3.connect(source) as conn:
            conn.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (body, "c1", "incoming", body, sent_at,
                          COUNTER + len(arrived) if received_at is None else received_at,
                          ALICE, 0, timer, started, extra_json))

    add.source = source
    signal_desktop.source = source
    yield add
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


def _source():
    return signal_desktop.source


def stored():
    return sorted(m.body for m in store.get_conversation(ALICE))


def test_a_message_that_arrives_late_is_still_synced(signal_desktop):
    signal_desktop("first", NOW - 3_600_000)
    desktop.sync_from_desktop()
    signal_desktop("sent long ago, delivered now", NOW - 30 * DAY)
    assert desktop.sync_from_desktop()["imported"] == 1
    assert stored() == ["first", "sent long ago, delivered now"]


def test_a_future_dated_message_does_not_hide_later_ones(signal_desktop):
    signal_desktop("from a wrong clock", NOW + 365 * DAY)
    desktop.sync_from_desktop()
    signal_desktop("normal", NOW)
    assert desktop.sync_from_desktop()["imported"] == 1
    assert int(store.get_meta("desktop_last_sync")) <= int(time.time() * 1000)
    assert int(store.get_meta("desktop_last_received")) == COUNTER + 2


def test_an_incremental_sync_reads_only_what_arrived_since(signal_desktop):
    for i in range(300):
        signal_desktop(f"m{i:03}", NOW - 300 + i)
    assert desktop.sync_from_desktop()["total"] == 300
    store.delete_conversation_messages(ALICE)
    signal_desktop("new", NOW)
    result = desktop.sync_from_desktop()
    assert result["total"] == 1  # what was deleted locally stays deleted
    assert result["incremental"] is True and result["since"]


def test_the_first_sync_after_an_upgrade_carries_on_from_the_old_mark(signal_desktop):
    signal_desktop("imported by 1.44 and deleted since", NOW - 10 * DAY)
    signal_desktop("newer", NOW - 1000)
    store.set_meta("desktop_last_sync", str(NOW - 5 * DAY))
    assert desktop.sync_from_desktop()["total"] == 1
    assert stored() == ["newer"]
    assert int(store.get_meta("desktop_last_received")) == COUNTER + 2


def test_a_poisoned_old_mark_gets_one_full_rescan(signal_desktop):
    signal_desktop("skipped for months", NOW - 30 * DAY)
    store.set_meta("desktop_last_sync", str(NOW + 365 * DAY))
    assert desktop.sync_from_desktop()["imported"] == 1
    assert desktop.sync_from_desktop()["total"] == 0  # no overlap back past the first sync
    assert int(store.get_meta("desktop_last_sync")) <= int(time.time() * 1000)


def test_a_counter_ahead_of_the_clock_is_not_trusted(signal_desktop):
    signal_desktop("odd", NOW, received_at=NOW + 365 * DAY)
    desktop.sync_from_desktop()
    assert int(store.get_meta("desktop_last_received")) <= int(time.time() * 1000)


def test_expired_messages_are_not_imported_and_the_timer_is_kept(signal_desktop):
    signal_desktop("gone", NOW - DAY, timer=60, started=NOW - DAY)
    signal_desktop("gone, old schema", NOW - DAY + 1,
                   extra_json=json.dumps({"expireTimer": 60, "expirationStartTimestamp": NOW - DAY}))
    signal_desktop("running", NOW - 2000, timer=3600, started=NOW - 1000)
    signal_desktop("not read yet", NOW - 1500, timer=60)
    signal_desktop("plain", NOW - 1200)
    assert desktop.sync_from_desktop()["imported"] == 3
    got = {m.body: (m.expires_in_seconds, m.extras) for m in store.get_conversation(ALICE)}
    assert got["running"] == (3600, {"expires_in_seconds": 3600, "expires_at": NOW - 1000 + 3_600_000})
    assert got["not read yet"] == (60, {"expires_in_seconds": 60})
    assert got["plain"] == (None, {})


# ── what the user deleted stays deleted ──────────────────────────────────────

DELETES = {
    "clear": lambda: store.clear_store(),
    "conversation": lambda: store.delete_conversation_messages(ALICE),
    "prune": lambda: store.prune_old_messages(days=1),
}


@pytest.fixture(params=sorted(DELETES))
def delete(request):
    return DELETES[request.param]


def test_the_next_syncs_do_not_bring_deleted_messages_back(signal_desktop, delete):
    signal_desktop("old one", NOW - 3 * DAY)
    signal_desktop("old two", NOW - 2 * DAY)
    desktop.sync_from_desktop()
    delete()
    desktop.sync_from_desktop()
    signal_desktop("after", NOW)
    desktop.sync_from_desktop()
    desktop.sync_from_desktop()
    assert stored() == ["after"]


@pytest.mark.parametrize("old_mark", [NOW - 2 * DAY + 1000, NOW + 365 * DAY, None],
                         ids=["upgraded", "poisoned-mark", "never-synced"])
def test_nor_does_the_first_sync_after_a_delete(signal_desktop, delete, old_mark):
    signal_desktop("old one", NOW - 3 * DAY)
    signal_desktop("old two", NOW - 2 * DAY)
    store.save_messages_batch(desktop._read_messages_from_plain_db(_source(), own_number=OWN))
    if old_mark:
        store.set_meta("desktop_last_sync", str(old_mark))
    delete()
    signal_desktop("after", int(time.time() * 1000) + 1)
    desktop.sync_from_desktop()
    desktop.sync_from_desktop()  # the overlap must not reach back either
    assert stored() == ["after"]


def test_the_first_sync_after_an_upgrade_sets_a_floor(signal_desktop):
    signal_desktop("deleted under 1.44", NOW - 10 * DAY)
    store.set_meta("desktop_last_sync", str(NOW - 5 * DAY))
    desktop.sync_from_desktop()
    desktop.sync_from_desktop()
    assert stored() == []


def test_a_replaced_desktop_database_is_not_hidden_by_an_old_floor(signal_desktop):
    store.set_meta("desktop_last_received", str(COUNTER + 1_000_000))
    store.clear_store()
    signal_desktop("in the new database", NOW)
    desktop.sync_from_desktop()  # reads nothing, but learns where the new counter is
    signal_desktop("next", NOW + 1)
    desktop.sync_from_desktop()
    assert "next" in stored()


def test_an_explicit_full_import_may_restore(signal_desktop):
    signal_desktop("old", NOW - DAY)
    desktop.sync_from_desktop()
    store.clear_store()
    desktop.import_from_desktop()
    assert stored() == ["old"]


# ── late arrivals that the old mark had already passed ───────────────────────

def upgraded(signal_desktop, *, deleted=False):
    """What 1.44 left behind: imported up to "newest", then one more that arrived with an old date."""
    signal_desktop("deleted under 1.44", NOW - 10 * DAY)
    signal_desktop("newest at the last 1.44 sync", NOW - 5 * DAY)
    store.save_messages_batch(desktop._read_messages_from_plain_db(_source(), own_number=OWN)[1:])
    store.set_meta("desktop_last_sync", str(NOW - 5 * DAY))
    signal_desktop("arrived late", NOW - 30 * DAY)


def test_the_first_sync_after_an_upgrade_fetches_what_the_old_mark_skipped(signal_desktop):
    upgraded(signal_desktop)
    assert desktop.sync_from_desktop()["imported"] == 1
    desktop.sync_from_desktop()
    assert stored() == ["arrived late", "newest at the last 1.44 sync"]


def test_a_failed_first_sync_leaves_the_late_arrival_for_the_next(signal_desktop, monkeypatch):
    upgraded(signal_desktop)
    with monkeypatch.context() as patch:
        patch.setattr(store, "save_messages_batch", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("x")))
        with pytest.raises(sqlite3.OperationalError):
            desktop.sync_from_desktop()
    assert store.get_meta("desktop_last_received") is None
    assert desktop.sync_from_desktop()["imported"] == 1


@pytest.mark.parametrize("incremental", [True, False])
def test_a_sync_that_fails_after_storing_says_whether_it_was_incremental(signal_desktop, monkeypatch, incremental):
    signal_desktop("stored", NOW - 1000)
    if incremental:
        store.set_meta("desktop_last_sync", str(NOW - DAY))
    real = store.set_meta

    def failing(key, value):
        if key == "desktop_last_received":
            raise sqlite3.OperationalError("disk full")
        real(key, value)

    monkeypatch.setattr(store, "set_meta", failing)
    inserted = []
    with pytest.raises(sqlite3.OperationalError) as raised:
        desktop.sync_from_desktop(inserted=inserted)
    assert [m.body for m in inserted] == ["stored"] and raised.value.incremental is incremental

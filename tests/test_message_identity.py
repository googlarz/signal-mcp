"""A stored message is (timestamp, author, conversation), whichever source it came from."""

import sqlite3
from datetime import datetime

import pytest

from signal_mcp import store
from signal_mcp.client import SignalClient
from signal_mcp.models import Message

OWN = "+15550000000"
ALICE, BOB = "+15550000001", "+15550000002"
ALICE_UUID, BOB_UUID = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
TS = 1_700_000_000_123


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "identity.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    yield
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


def msg(sender, *, recipient=None, group_id=None, ts=TS, id=None, body="hi"):
    return Message(id=id or str(ts), sender=sender, recipient=recipient, group_id=group_id,
                   body=body, timestamp=datetime.fromtimestamp(ts / 1000))


def rows():
    with store._db() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT id, sender, recipient, group_id FROM messages ORDER BY rowid")]


def save(*messages):
    return [store.save_message(m, OWN) for m in messages]


@pytest.mark.parametrize("first, second", [
    (msg(ALICE, group_id="g1"), msg(BOB, group_id="g1")),
    (msg(ALICE_UUID, group_id="g1"), msg(BOB_UUID, group_id="g1")),
    (msg(ALICE, group_id="g1"), msg(ALICE, group_id="g2")),
    (msg(ALICE, group_id="g1"), msg(ALICE)),
    (msg(ALICE), msg(BOB)),
    (msg(ALICE), msg(OWN, recipient=ALICE)),
    (msg(ALICE_UUID), msg(OWN, recipient=ALICE_UUID)),
    (msg(OWN, group_id="g1"), msg(ALICE_UUID, group_id="g1")),
    (msg(OWN, recipient=ALICE), msg(OWN, recipient=BOB)),
], ids=["group-senders", "group-uuid-senders", "two-groups", "group-and-direct", "two-directs",
        "in-and-out", "in-and-out-uuid", "own-vs-uuid-in-group", "two-recipients"])
def test_provably_different_messages_are_both_kept(first, second):
    first.id = second.id = str(TS)  # models are shared between parametrised runs
    assert save(first, second) == [True, True]
    assert [r[0] for r in rows()] == [str(TS), f"{TS}_2"]
    assert second.id == f"{TS}_2"


def test_a_third_message_at_the_same_time_gets_the_next_suffix():
    assert save(msg(ALICE), msg(BOB), msg("+15550000003")) == [True] * 3
    assert [r[0] for r in rows()] == [str(TS), f"{TS}_2", f"{TS}_3"]


@pytest.mark.parametrize("first, second", [
    (msg(ALICE, group_id="g1"), msg(ALICE_UUID, group_id="g1")),
    (msg(ALICE_UUID, group_id="g1"), msg(ALICE, group_id="g1")),
    (msg("PNI:" + ALICE_UUID), msg(ALICE)),
    (msg("alice.42"), msg(ALICE)),
    (msg("me", recipient=ALICE), msg(OWN, recipient=ALICE)),
    (msg(""), msg(ALICE)),
    (msg(OWN, recipient="alice.42"), msg(OWN, recipient=ALICE)),
    (msg(OWN, recipient=ALICE, id=f"sent_{TS}_{ALICE}"), msg(OWN, recipient=ALICE)),
    (msg(OWN, group_id="g1", id=f"sent_{TS}_g1"), msg(OWN, group_id="g1")),
], ids=["live-number-then-desktop-uuid", "desktop-uuid-then-live-number", "pni", "username", "me",
        "no-author", "username-recipient", "mcp-send-then-import", "mcp-group-send-then-import"])
def test_the_same_message_from_two_sources_is_one_row(first, second):
    if not first.id.startswith("sent_"):
        first.id = str(TS)
    second.id = str(TS)
    assert save(first, second) == [True, False]
    assert len(rows()) == 1


def test_an_mcp_send_keeps_its_id():
    assert save(msg(ALICE), msg(OWN, recipient=BOB, id=f"sent_{TS}_{BOB}")) == [True, True]
    assert [r[0] for r in rows()] == [str(TS), f"sent_{TS}_{BOB}"]


def test_a_batch_reimport_is_idempotent_and_reports_what_it_inserted():
    batch = [msg(ALICE, group_id="g1"), msg(BOB, group_id="g1"), msg(ALICE_UUID, group_id="g1", ts=TS + 1)]
    inserted: list = []
    assert store.save_messages_batch(batch, OWN, inserted) == (3, 0)
    assert [m.id for m in inserted] == [str(TS), f"{TS}_2", str(TS + 1)]
    again: list = []
    fresh = [msg(ALICE, group_id="g1"), msg(BOB, group_id="g1"), msg(ALICE_UUID, group_id="g1", ts=TS + 1)]
    assert store.save_messages_batch(fresh, OWN, again) == (0, 3)
    assert again == [] and len(rows()) == 3
    with store._db() as conn:
        conn.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)")


def test_edit_reaches_the_row_under_any_of_the_authors_identifiers():
    save(msg(ALICE_UUID, group_id="g1", body="before"))
    assert store.update_message_body(TS, "after", [ALICE, ALICE_UUID]) is True
    assert store.get_message_body(TS, ALICE_UUID) == "after"
    assert store.update_message_body(TS + 5, "x", [ALICE]) is False


def test_a_reaction_synced_from_the_phone_is_not_stored():
    envelope = {"envelope": {"source": OWN, "timestamp": TS, "syncMessage": {"sentMessage": {
        "destination": ALICE, "timestamp": TS,
        "reaction": {"emoji": "x", "targetSentTimestamp": TS - 1},
    }}}}
    assert SignalClient(account=OWN)._parse_envelope(envelope) is None


def test_a_direct_read_of_the_schema_still_has_one_table():
    store.init_db()
    with sqlite3.connect(store.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0

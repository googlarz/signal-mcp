"""One handler for every envelope, whichever path received it."""

import json
import stat

import pytest

import signal_mcp.client as client_mod
import signal_mcp.config as config
from signal_mcp import store
from signal_mcp.client import SignalClient

OWN = "+15550000000"
ALICE = "+15550000001"
ALICE_UUID = "11111111-1111-4111-8111-111111111111"
TS = 1_700_000_000_000


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "envelopes.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    monkeypatch.setattr(store, "_thread_local", type(store._thread_local)())
    yield
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()


@pytest.fixture
def client():
    return SignalClient(account=OWN)


def incoming(ts=TS, text="hello", **extra):
    return {"envelope": {"source": ALICE, "sourceNumber": ALICE, "sourceUuid": ALICE_UUID, "timestamp": ts,
                         "dataMessage": {"timestamp": ts, "message": text}, **extra}}


def incoming_edit(target=TS, text="fixed"):
    return {"envelope": {"source": ALICE, "sourceNumber": ALICE, "sourceUuid": ALICE_UUID, "timestamp": TS + 50,
                         "editMessage": {"targetSentTimestamp": target,
                                         "dataMessage": {"timestamp": TS + 50, "message": text}}}}


def sync_edit(target=TS, text="fixed"):
    return {"envelope": {"source": OWN, "timestamp": TS + 50, "syncMessage": {"sentMessage": {
        "destination": ALICE, "destinationNumber": ALICE, "timestamp": TS + 50,
        "editMessage": {"targetSentTimestamp": target,
                        "dataMessage": {"timestamp": TS + 50, "message": text}}}}}}


def bodies():
    with store._db() as conn:
        return [tuple(r) for r in conn.execute("SELECT timestamp, sender, body FROM messages ORDER BY rowid")]


def test_a_new_message_is_returned_once(client):
    assert client._handle_envelope(incoming()).body == "hello"
    assert client._handle_envelope(incoming()) is None
    assert bodies() == [(TS, ALICE, "hello")]


def test_a_receipt_is_returned_and_not_stored(client):
    receipt = {"envelope": {"source": ALICE, "timestamp": TS, "receiptMessage": {"type": "READ"}}}
    assert client._handle_envelope(receipt).receipt_type == "READ"
    assert client._handle_envelope(receipt).receipt_type == "READ"


def test_an_incoming_edit_updates_the_stored_message(client):
    client._handle_envelope(incoming())
    assert client._handle_envelope(incoming_edit()) is None
    assert bodies() == [(TS, ALICE, "fixed")]


def test_an_edit_reaches_a_message_stored_under_the_authors_uuid(client):
    client._handle_envelope({"envelope": {"source": ALICE_UUID, "timestamp": TS,
                                          "dataMessage": {"message": "hello"}}})
    client._handle_envelope(incoming_edit())
    assert bodies() == [(TS, ALICE_UUID, "fixed")]


def test_a_sync_edit_updates_our_own_message(client):
    client._handle_envelope({"envelope": {"source": OWN, "timestamp": TS, "syncMessage": {"sentMessage": {
        "destination": ALICE, "timestamp": TS, "message": "typo"}}}})
    assert client._handle_envelope(sync_edit()) is None
    assert bodies() == [(TS, OWN, "fixed")]


@pytest.mark.parametrize("envelope, sender, recipient",
                         [(incoming_edit(), ALICE, None), (sync_edit(), OWN, ALICE)], ids=["incoming", "sync"])
def test_an_edit_of_a_message_we_never_had_is_saved_at_its_time(client, envelope, sender, recipient):
    msg = client._handle_envelope(envelope)
    assert (msg.body, msg.sender, msg.recipient, msg.extras["edited"]) == ("fixed", sender, recipient, True)
    assert bodies() == [(TS, sender, "fixed")]
    assert client._handle_envelope(incoming() if recipient is None else envelope) is None  # no second copy


def test_a_bad_envelope_is_kept_aside_and_the_rest_goes_on(client):
    bad = {"envelope": {"source": ALICE, "timestamp": "not a number", "dataMessage": {"message": "secret"}}}
    got = [client._handle_envelope(e) for e in (incoming(), bad, incoming(TS + 1, "after"))]
    assert [m.body if m else None for m in got] == ["hello", None, "after"]
    kept = config.FAILED_ENVELOPES_FILE
    assert json.loads(kept.read_text()) == bad
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600


def test_a_message_the_store_refuses_is_kept_aside(client, monkeypatch):
    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "save_message", full)
    assert client._handle_envelope(incoming()) is None
    assert json.loads(config.FAILED_ENVELOPES_FILE.read_text()) == incoming()


def test_the_kept_envelopes_are_capped(client, monkeypatch, caplog):
    monkeypatch.setattr(client_mod, "_FAILED_ENVELOPES_CAP", 300)
    bad = {"envelope": {"timestamp": "x", "dataMessage": {"message": "y" * 100}}}
    for _ in range(5):
        client._handle_envelope(bad)
    assert 0 < config.FAILED_ENVELOPES_FILE.stat().st_size <= 300
    assert "full" in caplog.text and "yyyy" not in caplog.text


@pytest.mark.parametrize("envelope", [
    {"source": ALICE, "timestamp": TS, "dataMessage": {"message": "x", "expiresInSeconds": 60}},
    {"source": OWN, "timestamp": TS, "syncMessage": {"sentMessage": {
        "destination": ALICE, "timestamp": TS, "message": "x", "expiresInSeconds": 60}}},
], ids=["incoming", "sync"])
def test_the_disappearing_timer_is_kept(client, envelope):
    client._handle_envelope({"envelope": envelope})
    (stored,) = store.get_conversation(ALICE)
    assert stored.expires_in_seconds == 60 and stored.to_dict()["expires_in_seconds"] == 60

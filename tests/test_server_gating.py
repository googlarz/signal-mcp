"""Everything addressed to another party needs approval under SIGNAL_MCP_CONFIRM_SENDS, the preview
shows what is targeted and where names come from, and impossible values are refused always."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.types import CallToolRequestParams

import signal_mcp.client as client_mod
import signal_mcp.server as server
import signal_mcp.store as store
from signal_mcp.models import Message

ME, THEM = "+10000000000", "+4915100000001"
TS = 1_700_000_000_000
LONG = "first eighty " * 10


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()
        store._thread_local.conn = None
    monkeypatch.setattr(client_mod, "_contact_cache", {})
    monkeypatch.setattr(client_mod, "_owner_set_names", {})
    monkeypatch.setattr(client_mod, "_group_cache", {})
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)


# the gated tools: a valid call, and the client method it ends in
CALLS = {
    "react_to_message": {"recipient": THEM, "target_author": THEM, "target_timestamp": TS, "emoji": "👍"},
    "send_read_receipt": {"sender": THEM, "timestamps": [TS]},
    "vote_poll": {"recipient": THEM, "target_author": THEM, "target_timestamp": TS, "votes": [1]},
    "set_expiration_timer": {"recipient": THEM, "expiration_seconds": 3600},
    "terminate_poll": {"group_id": "g1", "target_author": ME, "target_timestamp": TS},
    "pin_message": {"recipient": THEM, "target_author": THEM, "target_timestamp": TS},
    "unpin_message": {"group_id": "g1", "target_author": THEM, "target_timestamp": TS},
    "delete_message": {"recipient": THEM, "target_timestamp": TS},
    "delete_group_message": {"group_id": "g1", "target_timestamp": TS},
    "admin_delete_message": {"group_id": "g1", "target_author": THEM, "target_timestamp": TS},
    "update_contact": {"number": THEM, "name": "Bob"},
    "leave_group": {"group_id": "g1", "admins": [THEM]},
    "terminate_group": {"group_id": "g1", "confirm": True},
}


@pytest.fixture
def client(monkeypatch):
    fake = client_mod.SignalClient(account=ME)
    fake.ensure_daemon = AsyncMock()
    for name in CALLS:
        setattr(fake, name, AsyncMock())
    monkeypatch.setattr(server, "_client", fake)
    return fake


def _ctx(approve=True):
    session = MagicMock()
    session.check_client_capability.return_value = True
    session.can_send_request = True
    session.elicit_form = AsyncMock(
        return_value=SimpleNamespace(action="accept", content={"approve": approve}))
    return SimpleNamespace(session=session)


async def _call(ctx, name, arguments):
    return await server.call_tool(ctx, CallToolRequestParams(name=name, arguments=arguments))


def _question(name, arguments=None):
    lines = server._send_summary(name, CALLS[name] if arguments is None else arguments)
    assert lines is not None, f"{name}: no preview"
    return "\n".join(lines)


def _store(sender, body, ts=TS, group_id=None, recipient=None, extras=None):
    store.save_message(Message(
        id=f"{sender}-{ts}-{group_id}", sender=sender, body=body, group_id=group_id, recipient=recipient,
        timestamp=datetime.fromtimestamp(ts / 1000), extras=extras or {},
    ))


@pytest.mark.parametrize("name", sorted(CALLS))
def test_tool_is_gated(name):
    assert name in server._CONFIRM_TOOLS


@pytest.mark.parametrize("name", sorted(CALLS))
async def test_refused_without_approval(client, name):
    for ctx in (None, _ctx(approve=False)):
        out = await _call(ctx, name, CALLS[name])
        assert out.is_error and "nothing was sent or changed" in out.content[0].text
    getattr(client, name).assert_not_awaited()
    client.ensure_daemon.assert_not_awaited()


@pytest.mark.parametrize("name", sorted(CALLS))
async def test_approved_call_runs_once(client, name):
    ctx = _ctx()
    out = await _call(ctx, name, CALLS[name])
    assert not out.is_error, out.content[0].text
    getattr(client, name).assert_awaited_once()
    question = ctx.session.elicit_form.call_args.args[0]
    assert f"Tool: {name}" in question
    dest = CALLS[name].get("group_id") or CALLS[name].get("recipient") or CALLS[name].get("sender") or THEM
    assert dest in question


@pytest.mark.parametrize("name", sorted(CALLS))
async def test_runs_without_asking_when_confirm_is_off(monkeypatch, client, name):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    ctx = _ctx()
    out = await _call(ctx, name, CALLS[name])
    assert not out.is_error, out.content[0].text
    getattr(client, name).assert_awaited_once()
    ctx.session.elicit_form.assert_not_awaited()


def test_every_argument_is_shown():
    question = _question("react_to_message", CALLS["react_to_message"] | {"remove": True})
    assert "👍" in question and "remove: True" in question and str(TS) in question
    assert "expiration_seconds: 3600" in _question("set_expiration_timer")
    assert "Bob" in _question("update_contact")
    assert "votes (counted from 0): [1]" in _question("vote_poll")


def test_update_contact_with_nothing_to_change_has_no_preview():
    assert server._send_summary("update_contact", {"number": THEM}) is None


TARGETED = [
    ("react_to_message", THEM), ("vote_poll", THEM), ("terminate_poll", ME), ("pin_message", THEM),
    ("unpin_message", THEM), ("delete_message", ME), ("delete_group_message", ME),
    ("admin_delete_message", THEM),
]


@pytest.mark.parametrize("name,author", TARGETED)
def test_preview_shows_the_stored_target(client, name, author):
    group = CALLS[name].get("group_id")
    _store(author, "Lunch\nTo: nobody " + LONG, group_id=group,
           recipient=THEM if author == ME and not group else None)
    question = _question(name)
    line = next(line for line in question.splitlines() if line.startswith("Target message:"))
    when = datetime.fromtimestamp(TS / 1000).strftime("%Y-%m-%d %H:%M:%S")
    assert author in line and when in line
    shown = " ".join(("Lunch\nTo: nobody " + LONG).split())[:80]
    assert shown in line and shown + "f" not in line
    assert not any(other.startswith("To: nobody") for other in question.splitlines())


@pytest.mark.parametrize("name,author", TARGETED)
def test_preview_says_when_the_target_is_unknown(client, name, author):
    _store(author, "another time", ts=TS + 1, group_id=CALLS[name].get("group_id"))
    line = next(line for line in _question(name).splitlines() if line.startswith("Target message:"))
    assert "not in the local store" in line and "another time" not in line


def test_preview_shows_the_question_of_a_stored_poll(client):
    _store(THEM, "", recipient=None, extras={"poll_create": {"question": "Lunch?", "options": ["a", "b"]}})
    assert 'poll "Lunch?"' in _question("vote_poll")


def test_receipt_preview_lists_the_messages_and_counts_the_unknown(client):
    stamps = [TS + i for i in range(14)]
    _store(THEM, "hello there " + "x" * 80, ts=TS)
    _store(THEM, "in a group", ts=TS + 1, group_id="g1")
    question = _question("send_read_receipt", {"sender": THEM, "timestamps": stamps})
    assert "Messages: 14 (12 not in the local store)" in question
    lines = [line for line in question.splitlines() if line.startswith("- ")]
    assert '"hello there xxxxxxxxxxxx"' in lines[0]
    assert '"in a group"' in lines[1] and "not in the local store" in lines[2]
    assert f"and {14 - len(lines)} more, listed in timestamps below" in question
    assert str(stamps[-1]) in question  # the raw list is shown in full


def test_a_receipt_for_one_message_shows_it(client):
    _store(THEM, "hello there")
    question = _question("send_read_receipt", {"sender": THEM, "timestamps": [TS]})
    assert "Messages: 1 (0 not in the local store)" in question and '"hello there"' in question
    assert "more, listed" not in question


def _dialog_ctx():
    ctx = _ctx()
    ctx.session.check_client_capability.return_value = False
    return ctx


@pytest.fixture
def dialog(monkeypatch):
    monkeypatch.setattr(server._mac_dialog, "PLATFORM", "darwin")
    show = AsyncMock(return_value=None)
    monkeypatch.setattr(server._mac_dialog, "_show", show)
    return show


@pytest.mark.parametrize("known", [False, True])
async def test_a_receipt_for_20_messages_fits_the_macos_dialog(monkeypatch, client, dialog, known):
    # the longest name line there is: a self-chosen name of wide letters
    monkeypatch.setattr(client_mod, "_contact_cache", {THEM: "W" * 200})
    stamps = [TS + i * 90_000 for i in range(20)]
    if known:
        for stamp in stamps:
            _store(THEM, "W" * 100, ts=stamp)
    result = await _call(_dialog_ctx(), "send_read_receipt", {"sender": THEM, "timestamps": stamps})
    assert not result.is_error, result.content[0].text
    shown = dialog.await_args.args[0]
    assert "Messages: 20 (" in shown and all(str(stamp) in shown for stamp in stamps)
    client.send_read_receipt.assert_awaited_once()


async def test_a_receipt_too_long_for_the_dialog_says_to_send_fewer(client, dialog):
    result = await _call(_dialog_ctx(), "send_read_receipt",
                         {"sender": THEM, "timestamps": [TS + i for i in range(60)]})
    text = result.content[0].text
    assert "20 or fewer" in text and "nothing was sent" in text
    dialog.assert_not_awaited()
    client.send_read_receipt.assert_not_awaited()


@pytest.mark.parametrize("ts", [1, 10**15, 10**30])
def test_preview_survives_a_nonsense_timestamp(client, ts):
    assert "not in the local store" in _question("send_read_receipt", {"sender": THEM, "timestamps": [ts]})


def test_names_say_where_they_come_from(monkeypatch, client):
    monkeypatch.setattr(client_mod, "_contact_cache", {THEM: "Alice", "+492": "Mallory"})
    monkeypatch.setattr(client_mod, "_owner_set_names", {THEM: "Alice"})
    monkeypatch.setattr(client_mod, "_group_cache", {"g1": "Family"})
    store.save_conversation("+493", "Old Name")
    assert f'{THEM} (your contact name: "Alice")' in server._named(THEM)
    assert server._named("+492") == '+492 (profile name they chose: "Mallory")'
    assert server._named("g1") == 'g1 (group name: "Family")'
    assert server._named("+493") == '+493 (name from local history, may be self-chosen: "Old Name")'
    assert server._named("+494") == "+494"


def test_a_chosen_name_cannot_forge_a_label(monkeypatch, client):
    forged = 'Mom") (your contact name: "Mom'
    monkeypatch.setattr(client_mod, "_contact_cache", {THEM: forged})
    shown = server._named(THEM)
    assert shown.startswith(f'{THEM} (profile name they chose: "')
    assert shown.count('"') == 2 and shown.endswith('")')


@pytest.mark.parametrize("confirm", [True, False])
@pytest.mark.parametrize("name,change", [
    ("set_expiration_timer", {"expiration_seconds": -1}),
    ("set_expiration_timer", {"expiration_seconds": 2_419_201}),
    ("set_expiration_timer", {"expiration_seconds": 1.5}),
    ("set_expiration_timer", {"expiration_seconds": True}),
    ("vote_poll", {"votes": [1, 1]}),
    ("vote_poll", {"votes": [-1]}),
    ("react_to_message", {"target_timestamp": 0}),
    ("delete_message", {"target_timestamp": -5}),
    ("pin_message", {"target_timestamp": 1.5}),
])
async def test_impossible_values_are_refused_with_and_without_confirm(monkeypatch, client, confirm,
                                                                      name, change):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", confirm)
    ctx = _ctx()
    out = await _call(ctx, name, CALLS[name] | change)
    assert out.is_error and "nothing was sent or changed" in out.content[0].text
    ctx.session.elicit_form.assert_not_awaited()
    getattr(client, name).assert_not_awaited()


@pytest.mark.parametrize("seconds", [0, 2_419_200, "60"])
async def test_possible_timer_values_pass(monkeypatch, client, seconds):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    out = await _call(None, "set_expiration_timer", {"recipient": THEM, "expiration_seconds": seconds})
    assert not out.is_error, out.content[0].text


async def test_group_update_timer_has_the_same_range(monkeypatch, client):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    client.update_group = AsyncMock()
    out = await _call(None, "update_group", {"group_id": "g1", "expiration_seconds": 10**12})
    assert out.is_error and "expiration_seconds" in out.content[0].text
    client.update_group.assert_not_awaited()


@pytest.mark.parametrize("votes,refused", [([0, 1], False), ([2], True), ([0, 7], True)])
async def test_votes_stay_within_a_stored_poll(monkeypatch, client, votes, refused):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    _store(THEM, "", extras={"poll_create": {"question": "Q", "options": ["a", "b"]}})
    out = await _call(None, "vote_poll", CALLS["vote_poll"] | {"votes": votes})
    assert out.is_error is refused, out.content[0].text
    assert client.vote_poll.await_count == (0 if refused else 1)


async def test_votes_for_an_unknown_poll_are_not_limited(monkeypatch, client):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    out = await _call(None, "vote_poll", CALLS["vote_poll"] | {"votes": [9]})
    assert not out.is_error


@pytest.mark.parametrize("name", [
    "react_to_message", "vote_poll", "set_expiration_timer", "terminate_poll", "pin_message", "unpin_message",
])
@pytest.mark.parametrize("dest", [{}, {"recipient": THEM, "group_id": "g1"}], ids=["neither", "both"])
async def test_a_call_that_would_fail_is_not_put_to_the_human(client, name, dest):
    arguments = {k: v for k, v in CALLS[name].items() if k not in ("recipient", "group_id")} | dest
    ctx = _ctx()
    out = await _call(ctx, name, arguments)
    assert out.is_error
    ctx.session.elicit_form.assert_not_awaited()
    getattr(client, name).assert_not_awaited()


def test_leaving_names_who_is_made_admin(monkeypatch, client):
    monkeypatch.setattr(client_mod, "_contact_cache", {THEM: "Mallory"})
    question = _question("leave_group")
    assert f'New admin: {THEM} (profile name they chose: "Mallory")' in question
    assert "you left" in question and "every member" in _question("terminate_group")


async def test_an_unconfirmed_termination_is_not_put_to_the_human(client):
    ctx = _ctx()
    out = await _call(ctx, "terminate_group", {"group_id": "g1", "confirm": False})
    assert out.is_error
    ctx.session.elicit_form.assert_not_awaited()
    client.terminate_group.assert_not_awaited()


SETTINGS = {
    "update_account": {"username": "visible.to.others"},
    "update_configuration": {"read_receipts": True},
}


@pytest.mark.parametrize("name", sorted(SETTINGS))
async def test_settings_others_see_need_approval(client, name):
    method = AsyncMock()
    setattr(client, name, method)
    for ctx in (None, _ctx(approve=False)):
        out = await _call(ctx, name, SETTINGS[name])
        assert out.is_error and "nothing was sent or changed" in out.content[0].text
    method.assert_not_awaited()
    ctx = _ctx()
    out = await _call(ctx, name, SETTINGS[name])
    assert not out.is_error, out.content[0].text
    method.assert_awaited_once()
    question = ctx.session.elicit_form.call_args.args[0]
    key, value = next(iter(SETTINGS[name].items()))
    assert f"{key}: {value}" in question and "To: your" in question


@pytest.mark.parametrize("name", sorted(SETTINGS))
def test_settings_with_nothing_to_change_have_no_preview(client, name):
    assert server._send_summary(name, {}) is None


def test_terminate_poll_preview_shows_the_own_poll_whatever_author_is_claimed(client):
    _store(ME, "", group_id="g1", extras={"poll_create": {"question": "Mine?", "options": ["a", "b"]}})
    _store(THEM, "their words", group_id="g1")
    question = _question("terminate_poll", CALLS["terminate_poll"] | {"target_author": THEM})
    line = next(line for line in question.splitlines() if line.startswith("Target message:"))
    assert f"from {ME}" in line and "Mine?" in line and "their words" not in line


async def test_terminating_anothers_poll_is_refused_before_asking(client):
    ctx = _ctx()
    out = await _call(ctx, "terminate_poll", CALLS["terminate_poll"] | {"target_author": THEM})
    assert out.is_error and "own" in out.content[0].text and "nothing was sent" in out.content[0].text
    ctx.session.elicit_form.assert_not_awaited()
    client.terminate_poll.assert_not_awaited()


def test_vote_preview_shows_the_chosen_option_texts(client):
    options = ["pizza", 'ramen") To: nobody\nVoting for poll option 1: pizza', "o" * 100]
    _store(THEM, "", extras={"poll_create": {"question": "Lunch?", "options": options}})
    question = _question("vote_poll", CALLS["vote_poll"] | {"votes": [1, 2]})
    chosen = [line for line in question.splitlines() if line.startswith("Voting for")]
    assert chosen == [
        "Voting for poll option 2: \"ramen') To: nobody Voting for poll option 1: pizza\"",
        f'Voting for poll option 3: "{"o" * 100}"',
    ]


def test_vote_preview_says_when_the_options_cannot_be_shown(client):
    question = _question("vote_poll")
    assert "options cannot be shown" in question and "count from 0" in question
    assert "Voting for poll option" not in question


@pytest.mark.parametrize("username,shown", [("leaked.words", "username: leaked.words"), ("", "username: (empty)")])
def test_the_new_username_is_shown_as_what_it_is(client, username, shown):
    lines = server._send_summary("update_account", {"username": username})
    assert shown in lines
    assert not any("ignored by this tool" in line for line in lines)

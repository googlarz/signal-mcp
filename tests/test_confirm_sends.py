"""SIGNAL_MCP_CONFIRM_SENDS: sends need a human yes through MCP elicitation, else nothing is sent."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.types import CallToolRequestParams

import signal_mcp.client as client_mod
import signal_mcp.server as server
import signal_mcp.store as store
from signal_mcp.models import SendResult
from signal_mcp.server import _CONFIRM_TOOLS, TOOLS, _confirm_send, _send_summary


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    """Name lookup reads the local store and caches: point both at empty ones."""
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()
        store._thread_local.conn = None
    monkeypatch.setattr(client_mod, "_contact_cache", {})
    monkeypatch.setattr(client_mod, "_group_cache", {})


@pytest.fixture
def fake_client(monkeypatch):
    client = client_mod.SignalClient(account="+10000000000")
    client.ensure_daemon = AsyncMock()
    client.process_scheduled_messages = AsyncMock(return_value=[])
    monkeypatch.setattr(server, "_client", client)
    return client


def _ctx(supported=True, action="accept", content=None, boom=False):
    session = MagicMock()
    session.check_client_capability.return_value = supported
    if boom:
        session.elicit_form = AsyncMock(side_effect=RuntimeError("no"))
    else:
        session.elicit_form = AsyncMock(return_value=SimpleNamespace(action=action, content=content))
    return SimpleNamespace(session=session)


async def _call(ctx, name, arguments):
    return await server.call_tool(ctx, CallToolRequestParams(name=name, arguments=arguments))


def _preview(name, arguments):
    lines = _send_summary(name, arguments)
    assert lines is not None, f"{name}: no preview for {arguments}"
    return "\n".join(lines)


async def test_approved_send_goes_ahead():
    ctx = _ctx(content={"approve": True})
    assert await _confirm_send(ctx, "send_message", {"recipient": "+49", "message": "hi"}) is None
    assert "+49" in ctx.session.elicit_form.call_args.args[0]


@pytest.mark.parametrize("kwargs,expected", [
    ({"action": "decline"}, "did not approve"),
    ({"action": "cancel"}, "did not approve"),
    ({"content": {"approve": False}}, "did not approve"),
    ({"content": {"approve": "yes"}}, "did not approve"),
    ({"boom": True}, "Approval request failed"),
])
async def test_anything_but_a_clear_yes_blocks(kwargs, expected):
    ctx = _ctx(**kwargs)
    refusal = await _confirm_send(ctx, "send_message", {"recipient": "+49", "message": "x"})
    ctx.session.elicit_form.assert_awaited_once()
    assert expected in refusal and "nothing was sent" in refusal


async def test_client_without_elicitation_is_refused_not_skipped():
    args = {"recipient": "+49", "message": "x"}
    ctx = _ctx(supported=False)
    assert "cannot ask" in await _confirm_send(ctx, "send_message", args)
    ctx.session.elicit_form.assert_not_awaited()
    assert "cannot ask" in await _confirm_send(None, "send_message", args)


async def test_call_tool_refuses_before_sending(monkeypatch):
    from tests.conftest import call_tool
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    out = await call_tool("send_message", {"recipient": "+4915100000001", "message": "hi"})
    assert "nothing was sent" in out[0].text


def test_every_confirm_tool_exists():
    assert _CONFIRM_TOOLS <= {t.name for t in TOOLS}


def test_edits_and_polls_need_approval():
    assert {"edit_message", "create_poll"} <= _CONFIRM_TOOLS


@pytest.mark.parametrize("name,arguments", [
    ("edit_message", {"recipient": "+4915100000001", "target_timestamp": 5, "message": "new"}),
    ("create_poll", {"group_id": "g1", "question": "Q?", "options": ["a", "b"]}),
])
async def test_declined_edit_and_poll_never_reach_the_client(monkeypatch, fake_client, name, arguments):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    method = AsyncMock()
    monkeypatch.setattr(fake_client, name, method)
    ctx = _ctx(action="decline")
    out = await _call(ctx, name, arguments)
    ctx.session.elicit_form.assert_awaited_once()
    assert out.is_error and "nothing was sent" in out.content[0].text
    method.assert_not_awaited()


async def test_invalid_call_is_rejected_without_asking(monkeypatch, fake_client):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    ctx = _ctx(content={"approve": True})
    out = await _call(ctx, "edit_message", {"recipient": "+4915100000001", "message": "new"})
    assert "target_timestamp" in out.content[0].text
    ctx.session.elicit_form.assert_not_awaited()


def test_edit_preview_shows_destination_target_and_new_text():
    out = _preview("edit_message", {"recipient": "+4915100000001", "target_timestamp": 1700, "message": "new\ntext"})
    assert "recipient: +491" in out and "1700" in out and "new\n    text" in out
    assert _send_summary("edit_message", {"target_timestamp": 1, "message": "x"}) is None


def test_poll_preview_shows_destination_question_and_every_option():
    out = _preview("create_poll", {"group_id": "g1", "question": "Lunch?",
                                   "options": ["pizza", "ramen", "o" * 700], "multi_select": True})
    assert "group_id: g1" in out and "Lunch?" in out and "multi_select: True" in out
    assert "pizza" in out and "ramen" in out and "o" * 700 in out


def test_group_id_wins_over_recipient_and_the_preview_says_so():
    out = _preview("create_poll", {"group_id": "g1", "recipient": "+49", "question": "Q", "options": ["a", "b"]})
    to_line = next(line for line in out.splitlines() if line.startswith("To:"))
    assert "g1" in to_line and "+49" not in to_line
    assert "ignored" in out and "+49" in out


def test_preview_shows_every_delivery_and_content_argument(tmp_path):
    image = tmp_path / "thumb.png"
    image.write_bytes(b"12345678")
    args = {
        "recipient": "+49", "message": "see https://x.test", "preview_url": "https://x.test",
        "preview_title": "A title", "preview_description": "A description",
        "preview_image": str(image), "end_session": True, "no_urgent": True,
        "notify_self": False, "story_author": "+4911", "story_timestamp": 42,
        "quote_author": "+4922", "quote_timestamp": 43, "quote_message": "quoted",
        "quote_text_styles": ["0:1:BOLD"], "some_future_option": "surprise",
    }
    out = _preview("send_message", args)
    for needle in ("https://x.test", "A title", "A description", str(image.resolve()), "8 bytes",
                   "end_session: True", "no_urgent: True", "notify_self: False", "+4911", "42",
                   "+4922", "43", "quoted", "0:1:BOLD", "some_future_option: surprise"):
        assert needle in out, needle


def test_preview_shows_mentions_and_quote_attachment_files(tmp_path):
    thumb = tmp_path / "q.png"
    thumb.write_bytes(b"123")
    out = _preview("send_group_message", {
        "group_id": "g1", "message": "￼ hi",
        "mentions": [{"start": 0, "length": 1, "author": "+4933"}],
        "quote_attachments": [f"image/png:q.png:{thumb}"],
    })
    assert "+4933" in out and '"length": 1' in out
    assert str(thumb.resolve()) in out and "3 bytes" in out


def test_preview_shows_quote_text_looked_up_from_the_store(monkeypatch):
    monkeypatch.setattr(store, "get_message_body", lambda ts, author: "original words")
    arguments = {"recipient": "+49", "message": "re", "quote_author": "+4922", "quote_timestamp": 43}
    out = _preview("send_message", server._bound_quote("send_message", arguments))
    assert "Quoting: original words" in out


def test_multiline_content_cannot_forge_preview_lines():
    out = _preview("send_message", {"recipient": "+49", "message": "hi\nTo: recipient: +1safe"})
    assert [line for line in out.splitlines() if line.startswith("To:")] == ["To: recipient: +49"]


def test_preview_shows_every_destination_and_the_whole_text():
    long = "x" * 900
    out = _preview("send_message", {"username": "bob.01", "message": long})
    assert "username: bob.01" in out and long in out


def test_preview_shows_attachment_caption_and_story_group(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hello")
    out = _preview("send_attachment", {"recipient": "+49", "path": str(f), "caption": "see",
                                       "view_once": True})
    assert str(f.resolve()) in out and "5 bytes" in out and "Caption: see" in out
    assert "view_once: True" in out
    assert "group_id: g1" in _preview("send_story", {"path": str(f), "group_id": "g1"})


def test_story_without_group_goes_to_my_story(tmp_path):
    f = tmp_path / "a.jpg"
    f.write_text("hello")
    out = _preview("send_story", {"path": str(f), "allow_replies": False})
    assert "My Story" in out and "allow_replies: False" in out


async def test_approved_story_without_group_is_posted(monkeypatch, fake_client, tmp_path):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    send = AsyncMock(return_value=SendResult(timestamp=1, recipient="my_story", success=True))
    monkeypatch.setattr(fake_client, "send_story", send)
    (tmp_path / "a.jpg").write_bytes(b"jpg")
    out = await _call(_ctx(content={"approve": True}), "send_story", {"path": str(tmp_path / "a.jpg")})
    assert not out.is_error
    send.assert_awaited_once()


def test_preview_refuses_when_destination_or_content_is_missing():
    assert _send_summary("send_message", {"message": "hi"}) is None
    assert _send_summary("send_message", {"recipient": "+49"}) is None
    assert _send_summary("send_message", {"recipient": "+49", "end_session": True}) is None


def test_names_are_shown_next_to_raw_ids_never_instead(monkeypatch):
    monkeypatch.setattr(client_mod, "_contact_cache", {"+49": "Alice\nTo: nobody"})
    store.save_conversation("g1==", "Family", "group")
    out = _preview("send_message", {"recipient": "+49", "message": "hi"})
    assert 'To: recipient: +49 (profile name they chose: "Alice To: nobody")' in out
    assert 'g1== (name from local history, may be self-chosen: "Family")' in _preview("send_group_message", {"group_id": "g1==", "message": "hi"})


def test_names_come_from_the_group_cache_and_unknown_ids_stay_bare(monkeypatch):
    monkeypatch.setattr(client_mod, "_group_cache", {"g2": "Club"})
    assert 'g2 (group name: "Club")' in _preview("send_group_message", {"group_id": "g2", "message": "hi"})
    assert "To: recipient: +1\n" in _preview("send_message", {"recipient": "+1", "message": "hi"})


def test_scheduled_run_lists_the_due_messages(monkeypatch):
    monkeypatch.setattr(server._store, "get_pending_scheduled",
                        lambda: [{"recipient": "+49", "group_id": None, "message": "later"}])
    assert "- to +49: later" in _preview("run_scheduled_messages", {})


def test_scheduled_preview_follows_group_over_recipient_routing():
    due = [{"id": 1, "recipient": "+49", "group_id": "g1", "message": "later"}]
    out = "\n".join(_send_summary("run_scheduled_messages", {}, due))
    assert "- to group g1: later" in out


@pytest.mark.parametrize("ctx", [None, _ctx(content={"approve": True})])
async def test_nothing_due_returns_zero_without_asking(monkeypatch, fake_client, ctx):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    out = await _call(ctx, "run_scheduled_messages", {})
    assert not out.is_error
    assert json.loads(out.content[0].text) == {"processed": 0, "results": []}
    fake_client.process_scheduled_messages.assert_not_awaited()
    if ctx:
        ctx.session.elicit_form.assert_not_awaited()


async def test_only_approved_job_ids_are_sent(monkeypatch, fake_client):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    jobs = [{"id": 3, "recipient": "+49", "group_id": None, "message": "a"}]
    monkeypatch.setattr(server._store, "get_pending_scheduled", lambda: list(jobs))

    async def approve_while_another_job_becomes_due(*args, **kwargs):
        jobs.append({"id": 4, "recipient": "+50", "group_id": None, "message": "sneaked in"})
        return SimpleNamespace(action="accept", content={"approve": True})

    ctx = _ctx()
    ctx.session.elicit_form = AsyncMock(side_effect=approve_while_another_job_becomes_due)
    out = await _call(ctx, "run_scheduled_messages", {})
    assert not out.is_error
    fake_client.process_scheduled_messages.assert_awaited_once_with(ids=[3])


async def test_declined_scheduled_run_sends_nothing(monkeypatch, fake_client):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    monkeypatch.setattr(server._store, "get_pending_scheduled",
                        lambda: [{"id": 3, "recipient": "+49", "group_id": None, "message": "a"}])
    ctx = _ctx(action="decline")
    out = await _call(ctx, "run_scheduled_messages", {})
    ctx.session.elicit_form.assert_awaited_once()
    assert out.is_error
    fake_client.process_scheduled_messages.assert_not_awaited()


async def test_confirm_off_runs_scheduled_without_ids(monkeypatch, fake_client):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    await _call(None, "run_scheduled_messages", {})
    fake_client.process_scheduled_messages.assert_awaited_once_with()


_JOB = {"recipient": "+4915112345678", "message": "happy birthday\nfrom me", "send_at": "2999-01-01T09:00:00"}


def test_scheduling_needs_approval_and_shows_when_and_that_it_goes_out_later():
    assert "schedule_message" in _CONFIRM_TOOLS
    out = _preview("schedule_message", _JOB)
    assert "To: recipient: +4915112345678" in out and "happy birthday\n    from me" in out
    assert "2999-01-01T09:00:00" in out
    assert "sent automatically" in out and "without asking again" in out


@pytest.mark.parametrize("approved", [True, False])
async def test_a_job_is_stored_only_when_approved(monkeypatch, fake_client, approved):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    ctx = _ctx(content={"approve": approved})
    out = await _call(ctx, "schedule_message", _JOB)
    ctx.session.elicit_form.assert_awaited_once()
    assert out.is_error is not approved
    assert len(store.list_scheduled_messages()) == int(approved)


@pytest.mark.parametrize("arguments,error", [
    ({"recipient": "+49", "message": "x"}, "send_at"),
    ({"message": "x", "send_at": "2999-01-01T09:00:00"}, "'recipient' or 'group_id'"),
    (_JOB | {"send_at": "soon"}, "Invalid send_at"),
    (_JOB | {"send_at": "2000-01-01T09:00:00"}, "must be in the future"),
])
async def test_unschedulable_job_is_rejected_without_asking(monkeypatch, fake_client, arguments, error):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    ctx = _ctx(content={"approve": True})
    out = await _call(ctx, "schedule_message", arguments)
    assert out.is_error and error in out.content[0].text
    ctx.session.elicit_form.assert_not_awaited()


def test_content_reaching_tools_are_gated():
    assert {"create_group", "update_group", "update_profile", "set_webhook"} <= _CONFIRM_TOOLS


def test_create_group_preview_shows_name_members_description_and_avatar(monkeypatch, tmp_path):
    monkeypatch.setattr(client_mod, "_contact_cache", {"+4915100000001": "Alice"})
    avatar = tmp_path / "av.png"
    avatar.write_bytes(b"1234567")
    out = _preview("create_group", {"name": "Club", "members": ["+4915100000001", "+492"],
                                    "description": "d" * 600, "avatar": str(avatar)})
    assert "Club" in out and '+4915100000001 (profile name they chose: "Alice")' in out and "+492" in out and "d" * 600 in out
    assert str(avatar.resolve()) in out and "7 bytes" in out


def test_update_group_preview_shows_group_changes_and_member_edits(tmp_path):
    avatar = tmp_path / "av.png"
    avatar.write_bytes(b"12")
    out = _preview("update_group", {"group_id": "g1", "name": "New name", "description": "New text",
                                    "add_members": ["+493"], "reset_link": True, "avatar": str(avatar)})
    assert "To: group_id: g1" in out and "New name" in out and "New text" in out
    assert "add_members: +493" in out and "reset_link: True" in out and "2 bytes" in out
    assert _send_summary("update_group", {"group_id": "g1"}) is None
    assert _send_summary("update_group", {"name": "x"}) is None


def test_update_profile_preview_shows_name_about_and_avatar_file(tmp_path):
    avatar = tmp_path / "me.jpg"
    avatar.write_bytes(b"123")
    out = _preview("update_profile", {"name": "Neo", "about": "the one", "avatar_path": str(avatar),
                                      "remove_avatar": False})
    assert "your profile" in out and "Neo" in out and "the one" in out
    assert str(avatar.resolve()) in out and "3 bytes" in out and "remove_avatar: False" in out
    assert _send_summary("update_profile", {}) is None


@pytest.mark.parametrize("arguments,expected", [
    ({"url": "http://x.test/hook?k=1"}, "http://x.test/hook?k=1"),
    ({"url": ""}, "clear"),
    ({}, "clear"),
])
def test_webhook_preview_shows_url_or_that_it_clears(arguments, expected):
    out = _preview("set_webhook", arguments)
    assert expected in out and "webhook" in out.lower()


def test_preview_order_is_destination_files_then_long_text_regardless_of_argument_order(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x")
    args = {"message": "L" * 500, "caption": "cap", "zzz_blob": "b" * 500, "view_once": True,
            "path": str(f), "recipient": "+49", "end_session": True}
    forward = _preview("send_attachment", args)
    backward = _preview("send_attachment", dict(reversed(list(args.items()))))
    assert forward == backward
    positions = [forward.index(needle) for needle in
                 ("To: recipient", "Attachment:", "end_session", "view_once", "cap", "L" * 500)]
    assert positions == sorted(positions)
    assert forward.index("view_once") < forward.index("zzz_blob")


@pytest.mark.parametrize("emoji", [
    "👍", "👍🏽", "❤️", "❤", "🇩🇪", "1️⃣", "👨‍👩‍👧‍👦", "🏳️‍🌈", "🧑🏽‍🤝‍🧑🏿", "✅", "⭐", "‼️", "🫩",
    "🏴\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",
    '\U0001f469\u200d\u2764\ufe0f\u200d\U0001f468', '\U0001f469\U0001f3fb\u200d\u2764\ufe0f\u200d\U0001f48b\u200d\U0001f468\U0001f3ff', '\U0001f9d1\u200d\U0001f91d\u200d\U0001f9d1', '\U0001faf1\U0001f3fb\u200d\U0001faf2\U0001f3ff', '\U0001f3f3\ufe0f\u200d\u26a7\ufe0f', '\U0001f3f4\u200d\u2620\ufe0f', '\U0001f408\u200d\u2b1b', '\U0001f415\u200d\U0001f9ba', '\U0001f43b\u200d\u2744\ufe0f', '\U0001f426\u200d\U0001f525', '\U0001f34b\u200d\U0001f7e9', '\U0001f344\u200d\U0001f7eb', '\u26d3\ufe0f\u200d\U0001f4a5', '\u2764\ufe0f\u200d\U0001f525', '\u2764\ufe0f\u200d\U0001fa79', '\U0001f441\ufe0f\u200d\U0001f5e8\ufe0f', '\U0001f62e\u200d\U0001f4a8', '\U0001f635\u200d\U0001f4ab', '\U0001f636\u200d\U0001f32b\ufe0f', '\U0001f642\u200d\u2194\ufe0f', '\U0001f6b6\u200d\u27a1\ufe0f', '\U0001f3c3\U0001f3fd\u200d\u2640\ufe0f\u200d\u27a1\ufe0f', '\U0001f937\u200d\u2642\ufe0f', '\U0001f575\ufe0f\u200d\u2640\ufe0f', '\u26f9\U0001f3ff\u200d\u2642\ufe0f', '\U0001f9d1\u200d\u2695\ufe0f', '\U0001f469\u200d\U0001f680', '\U0001f9d1\u200d\U0001f384', '\U0001f468\u200d\U0001f9bd', '\U0001f9d1\u200d\U0001f9d1\u200d\U0001f9d2\u200d\U0001f9d2', '\U0001f9d1\U0001f3fb\u200d\U0001f430\u200d\U0001f9d1\U0001f3ff', '\U0001f9d1\u200d\U0001fa70', '\xa9\ufe0f', '\U0001f170\ufe0f', '\U0001f201', '\U0001f004',
])
async def test_single_emoji_reactions_are_accepted(monkeypatch, fake_client, emoji):
    react = AsyncMock()
    monkeypatch.setattr(fake_client, "react_to_message", react)
    out = await _call(None, "react_to_message",
                      {"recipient": "+49", "target_author": "+49", "target_timestamp": 1, "emoji": emoji})
    assert not out.is_error, out.content[0].text
    react.assert_awaited_once()


@pytest.mark.parametrize("emoji", [
    "", "a", "1", "#", "ok", "👍👍", "👍 yes", "yes👍", "👍\n", "🇩🇪🇫🇷", "👍‍", "A️",
    "❤️️️", "🏴\U000e0068\U000e0069\U000e007f", "👍\U000e0068",
    "‍".join(["👍"] * 9), "\U0001f3fd", 5, ["👍"],
    '\U0001f170\u200d\U0001f171\u200d\U0001f17e\u200d\U0001f17f', '\U0001f170\u200d\U0001f171', '\U0001f201\u200d\U0001f004', '\u2780', '\u2713', '\u2654', '\u2605', '\u2610', '\U0001f469\u200d\u2780', '\U0001f469\u200d\u2713', '\U0001f44d\u200d\U0001f44d', '\U0001f650', '\U0001f800', '\U0001fa00',
])
async def test_free_text_reactions_are_rejected(monkeypatch, fake_client, emoji):
    react = AsyncMock()
    monkeypatch.setattr(fake_client, "react_to_message", react)
    out = await _call(None, "react_to_message",
                      {"recipient": "+49", "target_author": "+49", "target_timestamp": 1, "emoji": emoji})
    assert out.is_error and "single emoji" in out.content[0].text
    react.assert_not_awaited()


@pytest.mark.parametrize("args,key", [
    ({"recipient": "+49", "message": "the real text", "quote_attachments": ["text/plain:filler"] * 40}, "Text:"),
    ({"name": "the real name", "members": [f"+49{i}" for i in range(40)]}, "the real name"),
])
def test_long_lists_cannot_bury_the_text(args, key):
    from signal_mcp.server import _send_summary
    name = "create_group" if "members" in args else "send_message"
    lines = _send_summary(name, args)
    assert next(i for i, line in enumerate(lines) if key in line) < 10


async def test_null_emoji_counts_as_missing(fake_client):
    out = await _call(None, "react_to_message",
                      {"recipient": "+49", "target_author": "+49", "target_timestamp": 1, "emoji": None})
    assert out.is_error and "Missing required parameter(s): emoji" in out.content[0].text

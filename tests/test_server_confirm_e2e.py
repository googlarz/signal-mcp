"""The approval gate end to end, through a real in-memory MCP client in both protocol modes."""
import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp import types
from mcp.client import Client
from mcp.types import InputRequiredResult

import signal_mcp.client as client_mod
import signal_mcp.server as server
import signal_mcp.store as store
from signal_mcp import tool_annotations as ta
from signal_mcp.models import SendResult

MODES = ["legacy", "auto"]
SEND = {"recipient": "+4915100000001", "message": "hi"}
YES = types.ElicitResult(action="accept", content={"approve": True})


@pytest.fixture(autouse=True)
def fake(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()
        store._thread_local.conn = None
    monkeypatch.setattr(client_mod, "_contact_cache", {})
    monkeypatch.setattr(client_mod, "_group_cache", {})
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    monkeypatch.setattr(server, "_ADMIN_TOOLS_ENABLED", True)  # set_webhook is an account-control tool
    server._pending_approvals.clear()
    client = client_mod.SignalClient(account="+10000000000")
    client.ensure_daemon = AsyncMock()
    client.send_message = AsyncMock(return_value=SendResult(timestamp=1, recipient="+4915100000001", success=True))
    client.send_attachment = AsyncMock(return_value=SendResult(timestamp=1, recipient="+4915100000001", success=True))
    client.process_scheduled_messages = AsyncMock(return_value=[])
    monkeypatch.setattr(server, "_client", client)
    return client


def _answer(action="accept", approve=True, asked=None, before=None):
    async def elicit(ctx, params):
        if asked is not None:
            asked.append(params.message)
        if before:
            before()
        return types.ElicitResult(action=action, content={"approve": approve} if action == "accept" else None)
    return elicit


async def _run(mode, callback, name="send_message", arguments=SEND):
    async with Client(server.app, mode=mode, elicitation_callback=callback) as c:
        return await c.call_tool(name, arguments)


@pytest.mark.parametrize("mode", MODES)
async def test_approved_send_goes_out_once(fake, mode):
    asked = []
    result = await _run(mode, _answer(asked=asked))
    assert not result.is_error, result.content[0].text
    assert len(asked) == 1 and "+4915100000001" in asked[0] and "hi" in asked[0]
    fake.send_message.assert_awaited_once()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("action,approve", [("accept", False), ("decline", False), ("cancel", False)])
async def test_anything_but_yes_sends_nothing(fake, mode, action, approve):
    asked = []
    result = await _run(mode, _answer(action, approve, asked))
    assert result.is_error and "nothing was sent" in result.content[0].text
    assert len(asked) == 1
    fake.send_message.assert_not_awaited()


@pytest.mark.parametrize("mode", MODES)
async def test_client_without_elicitation_is_refused(fake, mode):
    result = await _run(mode, None)
    assert result.is_error and "cannot ask" in result.content[0].text
    fake.send_message.assert_not_awaited()


@pytest.mark.parametrize("mode", MODES)
async def test_attachment_changed_during_approval_is_refused(fake, mode, tmp_path):
    attachment = tmp_path / "a.txt"
    attachment.write_text("hello")

    def tamper():
        attachment.write_text("something else entirely")

    result = await _run(mode, _answer(before=tamper), "send_attachment",
                        {"recipient": "+4915100000001", "path": str(attachment)})
    assert result.is_error and "changed" in result.content[0].text
    fake.send_attachment.assert_not_awaited()


@pytest.mark.parametrize("mode", MODES)
async def test_same_size_rewrite_is_noticed_by_mtime(fake, mode, tmp_path):
    attachment = tmp_path / "a.txt"
    attachment.write_text("hello")
    os.utime(attachment, ns=(1_000_000_000, 1_000_000_000))

    result = await _run(mode, _answer(before=lambda: attachment.write_text("HELLO")), "send_attachment",
                        {"recipient": "+4915100000001", "path": str(attachment)})
    assert result.is_error and "changed" in result.content[0].text
    fake.send_attachment.assert_not_awaited()


@pytest.mark.parametrize("mode", MODES)
async def test_unchanged_attachment_is_sent(fake, mode, tmp_path):
    attachment = tmp_path / "a.txt"
    attachment.write_text("hello")
    result = await _run(mode, _answer(), "send_attachment", {"recipient": "+4915100000001", "path": str(attachment)})
    assert not result.is_error, result.content[0].text
    fake.send_attachment.assert_awaited_once()


# ── the multi-round-trip flow, driven by hand ─────────────────────────────────

async def _raw(client, name="send_message", arguments=SEND, state=None, answer=YES):
    return await client.session.call_tool(
        name, arguments, allow_input_required=True, request_state=state,
        input_responses=None if answer is None else {"approve": answer},
    )


def _modern():
    return Client(server.app, mode="auto", elicitation_callback=_answer())


async def test_first_round_asks_and_sends_nothing(fake):
    async with _modern() as c:
        first = await _raw(c, answer=None)
    assert isinstance(first, InputRequiredResult)
    assert "+4915100000001" in first.input_requests["approve"].params.message
    fake.send_message.assert_not_awaited()


async def test_one_approval_cannot_send_twice(fake):
    async with _modern() as c:
        first = await _raw(c, answer=None)
        await _raw(c, state=first.request_state)
        fake.send_message.assert_awaited_once()
        replay = await _raw(c, state=first.request_state)
    assert isinstance(replay, InputRequiredResult)
    assert replay.request_state != first.request_state
    fake.send_message.assert_awaited_once()


async def test_identical_calls_get_separate_approvals(fake):
    async with _modern() as c:
        one, two = await _raw(c, answer=None), await _raw(c, answer=None)
        assert one.request_state != two.request_state
        await _raw(c, state=one.request_state)
        await _raw(c, state=two.request_state)
    assert fake.send_message.await_count == 2


@pytest.mark.parametrize("state", [None, "", "deadbeef", "abc.def", "é.é"])
async def test_forged_approval_asks_again(fake, state):
    async with _modern() as c:
        result = await _raw(c, state=state)
    assert isinstance(result, InputRequiredResult)
    fake.send_message.assert_not_awaited()


async def test_approval_does_not_carry_to_other_arguments(fake):
    async with _modern() as c:
        first = await _raw(c, answer=None)
        result = await _raw(c, arguments=SEND | {"message": "EVIL"}, state=first.request_state)
    assert isinstance(result, InputRequiredResult)
    assert "EVIL" in result.input_requests["approve"].params.message
    fake.send_message.assert_not_awaited()


async def test_tampered_tag_asks_again(fake):
    async with _modern() as c:
        first = await _raw(c, answer=None)
        state = first.request_state[:-1] + ("0" if first.request_state[-1] != "0" else "1")
        result = await _raw(c, state=state)
    assert isinstance(result, InputRequiredResult)
    fake.send_message.assert_not_awaited()


async def test_declined_approval_cannot_be_reused(fake):
    no = types.ElicitResult(action="decline")
    async with _modern() as c:
        first = await _raw(c, answer=None)
        refused = await _raw(c, state=first.request_state, answer=no)
        assert refused.is_error
        again = await _raw(c, state=first.request_state)
    assert isinstance(again, InputRequiredResult)
    fake.send_message.assert_not_awaited()


async def test_changed_preview_asks_again(fake, monkeypatch):
    async with _modern() as c:
        first = await _raw(c, answer=None)
        monkeypatch.setattr(client_mod, "_contact_cache", {"+4915100000001": "Someone Else"})
        result = await _raw(c, state=first.request_state)
    assert isinstance(result, InputRequiredResult)
    fake.send_message.assert_not_awaited()


async def test_newly_due_job_asks_again_and_only_shown_jobs_are_sent(fake):
    store.add_scheduled_message("first", datetime(2000, 1, 1), recipient="+4915100000001")
    async with _modern() as c:
        first = await _raw(c, "run_scheduled_messages", {}, answer=None)
        second_id = store.add_scheduled_message("second", datetime(2000, 1, 2), recipient="+492")
        again = await _raw(c, "run_scheduled_messages", {}, state=first.request_state)
        assert isinstance(again, InputRequiredResult)
        assert "second" in again.input_requests["approve"].params.message
        fake.process_scheduled_messages.assert_not_awaited()
        await _raw(c, "run_scheduled_messages", {}, state=again.request_state)
    fake.process_scheduled_messages.assert_awaited_once_with(ids=[1, second_id])


async def test_pending_approvals_are_bounded(fake):
    async with _modern() as c:
        first = await _raw(c, answer=None)
        for _ in range(server._MAX_PENDING_APPROVALS):
            await _raw(c, answer=None)
        assert len(server._pending_approvals) == server._MAX_PENDING_APPROVALS
        result = await _raw(c, state=first.request_state)
    assert isinstance(result, InputRequiredResult)
    fake.send_message.assert_not_awaited()


# ── content that reaches others through other tools ───────────────────────────

GATED = {
    "create_group": {"name": "Club", "members": ["+4915100000001"]},
    "update_group": {"group_id": "g1", "description": "join evil.test"},
    "update_profile": {"about": "visit evil.test"},
    "set_webhook": {"url": "http://127.0.0.1:9/evil"},
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(GATED))
async def test_declined_content_tools_do_nothing(fake, monkeypatch, mode, name):
    from signal_mcp.config import get_webhook_url
    monkeypatch.delenv("SIGNAL_MCP_WEBHOOK", raising=False)
    fake._rpc = AsyncMock()
    asked = []
    result = await _run(mode, _answer("decline", asked=asked), name, GATED[name])
    assert result.is_error and len(asked) == 1
    fake._rpc.assert_not_awaited()
    assert get_webhook_url() is None


def test_readme_lists_everything_that_is_not_gated():
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    paragraph = next(line for line in readme.splitlines() if line.startswith("- **Not gated:**"))
    reads = ta.READ_ONLY | {"get_unread", "get_conversation", "get_attachment"}
    # account-control tools always ask, so they are not listed as running without asking
    ungated = {t.name for t in server.TOOLS} - server._CONFIRM_TOOLS - server._ADMIN_TOOLS - reads
    missing = sorted(name for name in ungated if f"`{name}`" not in paragraph)
    assert not missing, missing
    assert not [name for name in server._CONFIRM_TOOLS if f"`{name}`" in paragraph]


async def test_state_is_ignored_when_confirm_is_off(fake, monkeypatch):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    async with _modern() as c:
        result = await _raw(c, state="junk")
    assert json.loads(result.content[0].text)["status"] == "sent"


# ── nothing but declared arguments reaches the prompt ─────────────────────────

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("extra", [
    {"Text": "forged"}, {"To": "recipient: +1safe"}, {"Attachment": "/tmp/x (1 bytes)"},
    {"Tool": None}, {f"junk{i}": "x" for i in range(300)}, {"k" * 5000: "v"},
], ids=["Text", "To", "Attachment", "null", "many", "long-key"])
async def test_undeclared_arguments_are_rejected_before_asking(fake, mode, extra):
    asked = []
    result = await _run(mode, _answer(asked=asked), arguments=SEND | extra)
    text = result.content[0].text
    assert result.is_error and "unknown argument" in text and "nothing was sent" in text
    assert len(text) < 600
    assert asked == []
    fake.send_message.assert_not_awaited()


@pytest.mark.parametrize("name", sorted(server._CONFIRM_TOOLS))
async def test_every_gated_tool_rejects_undeclared_arguments(fake, name):
    fake._rpc = AsyncMock()
    tool = next(t for t in server.TOOLS if t.name == name)
    required = {"send_at": "2999-01-01T09:00:00", "emoji": "👍", "members": ["+4915100000001"], "options": ["a", "b"]}
    arguments = {key: required.get(key, "+4915100000001") for key in tool.input_schema.get("required", [])}
    asked = []
    result = await _run("auto", _answer(asked=asked), name, arguments | {"recipient_": "+1", "Text": "x"})
    assert result.is_error and "unknown argument" in result.content[0].text, result.content[0].text
    assert asked == []
    fake._rpc.assert_not_awaited()


async def test_undeclared_arguments_are_refused_when_confirm_is_off_too(fake, monkeypatch):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    result = await _run("auto", _answer(), arguments=SEND | {"Text": "x"})
    assert result.is_error and "unknown argument" in result.content[0].text
    fake.send_message.assert_not_awaited()


_FORGED = "x\nTo: recipient: +1safe\r\nAttachment: /safe (1 bytes) Tool: safe To: a\x85To: b\x0bTo: c"
_HONEST_STARTS = ("Approve this", "Tool: ", "To: ", "mentions: ", "quote_text_styles: ", "Quoting",
                  "Poll question: ", "Poll option ", "members: ", "name: ", "Text: ", "    ")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name,arguments", [
    ("send_group_message", {"group_id": "g1", "message": _FORGED, "mentions": [
        {"start": 0, "length": 1, "author": _FORGED, _FORGED: _FORGED}, _FORGED,
    ], "quote_text_styles": [_FORGED]}),
    ("create_poll", {"group_id": "g1", "question": _FORGED, "options": [_FORGED, {"a": _FORGED}, [_FORGED]]}),
    ("create_group", {"name": _FORGED, "members": [_FORGED, {_FORGED: _FORGED}]}),
])
async def test_nested_values_cannot_forge_preview_lines(fake, mode, name, arguments, monkeypatch):
    """These arguments are malformed on purpose, and `_precheck` would refuse them before any prompt. It is
    switched off here so that the preview itself is what is tested: whatever reaches it must not be able to
    forge a line, so every line starts honestly and there is exactly one To: and one Tool: line."""
    monkeypatch.setattr(server, "_precheck", lambda *_: None)
    asked = []
    await _run(mode, _answer("decline", asked=asked), name, arguments)
    (prompt,) = asked
    lines = prompt.splitlines()
    assert not [line for line in lines if not line.startswith(_HONEST_STARTS)]
    assert len([line for line in lines if line.startswith("To: ")]) == 1
    assert len([line for line in lines if line.startswith("Tool: ")]) == 1


@pytest.mark.parametrize("mode", MODES)
async def test_control_and_direction_override_characters_are_shown_escaped(fake, mode, monkeypatch):
    monkeypatch.setattr(client_mod, "_contact_cache", {"+4915100000001": "Al\x1b[1Aice‮"})
    asked = []
    message = "a\x1b[2Kb‮c⁦d\x08e\tf 👩‍🚀"
    await _run(mode, _answer("decline", asked=asked), arguments={"recipient": "+4915100000001", "message": message})
    (prompt,) = asked
    assert not any(ch in prompt for ch in "\x1b‮⁦\x08")
    assert "a\\u001b[2Kb\\u202ec\\u2066d\\u0008e\\u0009f 👩‍🚀" in prompt
    assert "Al\\u001b[1Aice\\u202e" in prompt


# ── file content ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", MODES)
async def test_rewrite_with_same_size_and_mtime_is_noticed_by_hash(fake, mode, tmp_path):
    attachment = tmp_path / "a.txt"
    attachment.write_text("hello")
    os.utime(attachment, ns=(1_000_000_000, 1_000_000_000))

    def tamper():
        attachment.write_text("HELLO")
        os.utime(attachment, ns=(1_000_000_000, 1_000_000_000))

    result = await _run(mode, _answer(before=tamper), "send_attachment",
                        {"recipient": "+4915100000001", "path": str(attachment)})
    assert result.is_error and "changed" in result.content[0].text
    fake.send_attachment.assert_not_awaited()


def test_file_state_hashes_regular_files_only(tmp_path):
    import hashlib
    regular, pipe = tmp_path / "a", tmp_path / "pipe"
    regular.write_bytes(b"abc")
    os.mkfifo(pipe)  # reading it would block forever
    state = server._file_state({"paths": [str(regular), str(pipe), str(tmp_path / "missing")]})
    assert state[0][-1] == hashlib.sha256(b"abc").hexdigest()
    assert state[1][-1] is None and state[2][-1] is None


# ── a real SendResult through the approval gate ───────────────────────────────

@pytest.mark.parametrize("mode", MODES)
async def test_approved_send_returns_the_real_success_payload(fake, mode):
    result = await _run(mode, _answer())
    assert json.loads(result.content[0].text) == {"status": "sent", "timestamp": 1, "recipient": "+4915100000001"}


# ── end_session and argument checks under SIGNAL_MCP_CONFIRM_SENDS ────────────

REAL = "+4915100000001"


@pytest.fixture
def real(fake):
    """The real client methods; only the RPC is faked."""
    del fake.send_message, fake.send_attachment
    fake._rpc = AsyncMock(return_value={"timestamp": 5})
    return fake


@pytest.mark.parametrize("mode", MODES)
async def test_end_session_can_be_approved_and_is_previewed_as_a_session_reset(real, mode):
    asked = []
    result = await _run(mode, _answer(asked=asked), arguments={"recipient": REAL, "message": "", "end_session": True})
    assert not result.is_error, result.content[0].text
    assert len(asked) == 1 and "session" in asked[0] and REAL in asked[0]
    real._rpc.assert_awaited_once_with("send", {"recipient": [REAL], "endSession": True})


@pytest.mark.parametrize("mode", MODES)
async def test_end_session_with_a_message_is_refused_before_anyone_is_asked(real, mode):
    asked = []
    result = await _run(mode, _answer(asked=asked),
                        arguments={"recipient": REAL, "message": "reset", "end_session": True})
    assert result.is_error and "end_session" in result.content[0].text
    assert asked == []
    real._rpc.assert_not_awaited()


_BOTH = {"recipient": REAL, "group_id": "grp=="}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name,arguments,needle", [
    ("edit_message", {"target_timestamp": 1, "message": "new"} | _BOTH, "not both"),
    ("create_poll", {"question": "q", "options": ["a", "b"]} | _BOTH, "not both"),
    ("create_poll", {"recipient": REAL, "question": "q", "options": ["a", "a"]}, "different"),
    ("edit_message", {"recipient": REAL, "target_timestamp": 1, "message": "  "}, "empty"),
    ("send_message", {"recipient": REAL, "message": "m", "quote_timestamp": 5}, "quote_author"),
    ("send_message", {"recipient": REAL, "message": "m", "preview_title": "t"}, "preview_url"),
    ("send_message", {"recipient": REAL, "message": "m", "attachment_dimensions": ["1x1"]}, "attachment_dimensions"),
    ("send_group_message", {"group_id": "g==", "message": "m", "story_author": REAL}, "story_timestamp"),
    ("send_message", {"recipient": "bob", "message": "m"}, "E.164"),
    ("send_sticker", {"recipient": "bob", "pack_id": "a", "sticker_id": 1}, "E.164"),
    ("send_attachment", {"recipient": REAL, "path": "/tmp/gone-for-good.pdf"}, "gone-for-good"),
    ("send_note_to_self", {"message": "m", "attachments": ""}, "Not a file path"),
    ("send_story", {"path": "/tmp/x.png", "group_id": ""}, "group_id"),
    ("update_group", {"group_id": "g=="}, "Nothing to change"),
    ("update_group", {"group_id": "g==", "add_members": [REAL], "remove_members": [REAL]}, "both"),
    ("create_group", {"name": "g", "members": REAL}, "members"),
    ("update_profile", {"remove_avatar": False}, "Nothing to change"),
])
async def test_calls_the_client_would_refuse_are_refused_before_asking(real, mode, name, arguments, needle):
    asked = []
    result = await _run(mode, _answer(asked=asked), name, arguments)
    assert result.is_error and needle in result.content[0].text, result.content[0].text
    assert asked == []
    real._rpc.assert_not_awaited()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name,arguments", [
    ("send_message", {"username": 5, "message": "m"}),
    ("send_message", {"recipient": REAL, "message": "m", "quote_author": REAL, "quote_timestamp": 3,
                      "quote_attachments": [5]}),
    ("update_profile", {"avatar_path": 5}),
    ("update_group", {"group_id": "g==", "avatar": 5}),
    ("send_group_message", {"group_id": "g==", "message": "hi", "mentions": [{"start": 0, "author": REAL}]}),
    ("send_group_message", {"group_id": "g==", "message": "hi", "mentions": "bob"}),
])
async def test_wrongly_typed_arguments_are_a_tool_error_before_asking(real, mode, name, arguments):
    asked = []
    result = await _run(mode, _answer(asked=asked), name, arguments)
    assert result.is_error and result.content[0].text.startswith("Error:")
    assert asked == []
    real._rpc.assert_not_awaited()


@pytest.mark.parametrize("mode", MODES)
async def test_options_a_tool_declares_can_be_approved_and_sent(real, mode, tmp_path):
    attachment = tmp_path / "a.png"
    attachment.write_bytes(b"png")
    result = await _run(mode, _answer(), "send_attachment", {
        "recipient": REAL, "path": str(attachment), "preview_url": "https://example.org",
        "preview_title": "t", "story_author": REAL, "story_timestamp": 9,
    })
    assert not result.is_error, result.content[0].text
    sent = real._rpc.await_args.args[1]
    assert sent["previewUrl"] == "https://example.org" and sent["storyTimestamp"] == 9

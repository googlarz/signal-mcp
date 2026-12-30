"""A tool must never report success for less than was asked, nor failure for something that was sent."""
import json
from datetime import datetime, timedelta

import httpx
import pytest
import respx

import signal_mcp.server as _server_mod
import signal_mcp.store as _store_mod
from signal_mcp.client import SignalClient
from signal_mcp.config import DAEMON_URL
from tests.conftest import call_tool

DM = "+4915100000001"
OTHER = "+4915100000002"
GROUP = "R1JPVVBJRA=="


def rpc_ok(result) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def reply(result):
    return httpx.Response(200, json=rpc_ok(result))


@pytest.fixture(autouse=True)
def reset_client(monkeypatch, tmp_path):
    monkeypatch.setattr(_store_mod, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(_store_mod, "_initialized_paths", set())
    if getattr(_store_mod._thread_local, "conn", None) is not None:
        _store_mod._thread_local.conn.close()
        _store_mod._thread_local.conn = None
    client = SignalClient(account="+10000000000")
    monkeypatch.setattr("signal_mcp.server._client", client)

    async def noop():
        pass

    monkeypatch.setattr(client, "ensure_daemon", noop)

    async def alive():
        return True

    monkeypatch.setattr(client, "_daemon_alive", alive)
    return client


async def run(name, arguments) -> str:
    return (await call_tool(name, arguments))[0].text


def params_of(route) -> dict:
    return json.loads(route.calls[0].request.read())["params"]


def stored_rows(where: str = "1=1") -> list:
    _store_mod.init_db()
    return _store_mod._connect().execute(f"SELECT id, body, extras FROM messages WHERE {where}").fetchall()


def a_file(tmp_path, name="a.pdf", size=3):
    path = tmp_path / name
    path.write_bytes(b"x" * size)
    return path


# ── 1. unknown arguments are always an error ─────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_undeclared_arguments_are_refused_without_confirm_sends():
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_message", {
        "recipient": DM, "message": "see files", "attachments": ["/tmp/a"], "mentions": [],
    })
    assert not route.called
    assert text.startswith("Error: unknown argument(s) for send_message: attachments, mentions")
    assert "Accepted:" in text and "recipient" in text


@respx.mock
@pytest.mark.asyncio
async def test_declared_arguments_still_work():
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_message", {"recipient": DM, "message": "hi", "no_urgent": True})
    assert route.called and json.loads(text)["status"] == "sent"


@pytest.mark.asyncio
async def test_schedule_message_refuses_attachments():
    text = await run("schedule_message", {
        "recipient": DM, "message": "m", "send_at": "2099-01-01T09:00:00", "attachments": ["/tmp/a"],
    })
    assert text.startswith("Error: unknown argument(s) for schedule_message: attachments")
    assert _store_mod.list_scheduled_messages() == []


# ── 2. send_note_to_self attachments ─────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_note_attachment_string_is_one_file_not_characters(tmp_path):
    first = a_file(tmp_path)
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_note_to_self", {"message": "n", "attachments": str(first)})
    assert params_of(route)["attachment"] == [str(first)]
    assert json.loads(text)["files"] == [{"name": "a.pdf", "bytes": 3}]


@respx.mock
@pytest.mark.asyncio
async def test_note_attachments_are_checked_and_deduped(tmp_path):
    first, second = a_file(tmp_path), a_file(tmp_path, "b.pdf", 7)
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_note_to_self", {
        "message": "n", "attachments": [str(first), str(second), str(first)],
    })
    assert len(params_of(route)["attachment"]) == 2
    assert [f["name"] for f in json.loads(text)["files"]] == ["a.pdf", "b.pdf"]
    assert json.loads(stored_rows("recipient = '+10000000000'")[0][2])["files"] == ["a.pdf", "b.pdf"]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("attachments", ["", [""], ["/tmp/definitely-not-here.pdf"], [5]])
async def test_note_bad_attachments_send_nothing(attachments):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_note_to_self", {"message": "n", "attachments": attachments})
    assert not route.called
    assert text.startswith("Error:")


@respx.mock
@pytest.mark.asyncio
async def test_note_without_attachments_is_unchanged():
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    data = json.loads(await run("send_note_to_self", {"message": "n", "attachments": []}))
    assert data == {"status": "sent", "timestamp": 5}


def test_note_schema_declares_every_option_its_description_names():
    tool = next(t for t in _server_mod.TOOLS if t.name == "send_note_to_self")
    declared = tool.input_schema["properties"]
    for name in ("quote_message", "quote_mentions", "quote_text_styles", "quote_attachments"):
        assert name in tool.description and name in declared


# ── 3. schedule_message ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_schedule_both_targets_is_refused():
    text = await run("schedule_message", {
        "recipient": DM, "group_id": GROUP, "message": "m", "send_at": "2099-01-01T09:00:00",
    })
    assert text.startswith("Error:") and "not both" in text
    assert _store_mod.list_scheduled_messages() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient", ["bob", "+123", DM + "\n", "+4915100000001 "])
async def test_schedule_validates_recipient_now(recipient):
    text = await run("schedule_message", {
        "recipient": recipient, "message": "m", "send_at": "2099-01-01T09:00:00",
    })
    assert text.startswith("Error:") and "E.164" in text
    assert _store_mod.list_scheduled_messages() == []


@respx.mock
@pytest.mark.asyncio
async def test_old_job_with_both_targets_fails_instead_of_dropping_one(reset_client):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    job = _store_mod.add_scheduled_message(
        "m", datetime.now() - timedelta(minutes=1), recipient=DM, group_id=GROUP)
    results = await reset_client.process_scheduled_messages()
    assert not route.called
    assert results[0]["id"] == job and results[0]["status"] == "failed"
    assert "not both" in results[0]["error"]


# ── 4. partial group failure ─────────────────────────────────────────────────

PARTIAL = {"timestamp": 1700000000000, "results": [
    {"recipientAddress": {"number": DM}, "type": "SUCCESS"},
    {"recipientAddress": {"number": OTHER}, "type": "UNREGISTERED_FAILURE"},
]}


@respx.mock
@pytest.mark.asyncio
async def test_partial_group_failure_names_both_sides_and_saves_the_message():
    respx.post(DAEMON_URL).mock(return_value=reply(PARTIAL))
    text = await run("send_group_message", {"group_id": GROUP, "message": "hello all"})
    assert text.startswith("Error:")
    assert DM in text and OTHER in text and "UNREGISTERED_FAILURE" in text
    assert "Do not resend to the recipients who received it" in text
    assert [row[1] for row in stored_rows(f"group_id = '{GROUP}'")] == ["hello all"]


@respx.mock
@pytest.mark.asyncio
async def test_all_recipients_failing_is_still_a_plain_failure_and_not_stored():
    failed = {"results": [{"recipientAddress": {"number": OTHER}, "type": "UNREGISTERED_FAILURE"}]}
    respx.post(DAEMON_URL).mock(return_value=reply(failed))
    text = await run("send_group_message", {"group_id": GROUP, "message": "hello all"})
    assert "recipient failure(s)" in text and "Do not resend" not in text
    assert stored_rows() == []


@respx.mock
@pytest.mark.asyncio
async def test_partial_failure_in_a_poll_says_who_got_it():
    respx.post(DAEMON_URL).mock(return_value=reply(PARTIAL))
    text = await run("create_poll", {"group_id": GROUP, "question": "q", "options": ["a", "b"]})
    assert DM in text and "Do not resend to the recipients who received it" in text


@respx.mock
@pytest.mark.asyncio
async def test_scheduled_job_records_the_partial_outcome(reset_client):
    respx.post(DAEMON_URL).mock(return_value=reply(PARTIAL))
    job = _store_mod.add_scheduled_message("m", datetime.now() - timedelta(minutes=1), group_id=GROUP)
    results = await reset_client.process_scheduled_messages()
    assert results[0]["status"] == "failed"
    assert DM in results[0]["error"] and "Do not resend" in results[0]["error"]
    stored = next(j for j in _store_mod.list_scheduled_messages(include_done=True) if j["id"] == job)
    assert "Do not resend" in stored["error"]


# ── 5. the daemon accepted the send but gave no usable reply ─────────────────

NO_TIMESTAMP = [None, [], {}, {"results": []}, {"timestamp": 0}]

SENDS = [
    ("send_message", {"recipient": DM, "message": "m"}),
    ("send_group_message", {"group_id": GROUP, "message": "m"}),
    ("send_note_to_self", {"message": "m"}),
    ("send_sticker", {"recipient": DM, "pack_id": "abc", "sticker_id": 1}),
    ("send_group_sticker", {"group_id": GROUP, "pack_id": "abc", "sticker_id": 1}),
    ("create_poll", {"recipient": DM, "question": "q", "options": ["a", "b"]}),
]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("result", NO_TIMESTAMP)
@pytest.mark.parametrize("name,arguments", SENDS)
async def test_accepted_send_without_timestamp_is_success_but_unconfirmed(name, arguments, result):
    respx.post(DAEMON_URL).mock(return_value=reply(result))
    out = await call_tool(name, arguments)
    data = json.loads(out[0].text)
    assert data["delivery_confirmed"] is False
    assert "timestamp" not in data


@respx.mock
@pytest.mark.asyncio
async def test_a_missing_result_key_is_unconfirmed_too():
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json={"jsonrpc": "2.0", "id": 1}))
    data = json.loads(await run("send_message", {"recipient": DM, "message": "m"}))
    assert data["status"] == "sent" and data["delivery_confirmed"] is False


@respx.mock
@pytest.mark.asyncio
async def test_unconfirmed_send_is_still_stored_locally():
    respx.post(DAEMON_URL).mock(return_value=reply(None))
    await run("send_message", {"recipient": DM, "message": "kept"})
    assert [row[1] for row in stored_rows(f"recipient = '{DM}'")] == ["kept"]


@respx.mock
@pytest.mark.asyncio
async def test_confirmed_send_has_a_timestamp_and_no_flag():
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 42}))
    data = json.loads(await run("send_message", {"recipient": DM, "message": "m"}))
    assert data["timestamp"] == 42 and "delivery_confirmed" not in data


@respx.mock
@pytest.mark.asyncio
async def test_end_session_with_null_result_is_success():
    respx.post(DAEMON_URL).mock(return_value=reply(None))
    data = json.loads(await run("send_message", {"recipient": DM, "message": "", "end_session": True}))
    assert data["status"] == "sent" and data["delivery_confirmed"] is False


@respx.mock
@pytest.mark.asyncio
async def test_scheduled_job_with_null_result_is_sent_not_failed(reset_client):
    respx.post(DAEMON_URL).mock(return_value=reply(None))
    job = _store_mod.add_scheduled_message("m", datetime.now() - timedelta(minutes=1), recipient=DM)
    results = await reset_client.process_scheduled_messages()
    assert results[0]["status"] == "sent" and results[0]["delivery_confirmed"] is False
    stored = next(j for j in _store_mod.list_scheduled_messages(include_done=True) if j["id"] == job)
    assert stored["status"] == "sent"


# ── 6. the local save fails after a successful send ──────────────────────────

@pytest.fixture
def broken_store(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(_store_mod, "save_message", boom)


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", SENDS[:5])
async def test_store_failure_after_send_is_a_warning_not_an_error(broken_store, name, arguments):
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    data = json.loads(await run(name, arguments))
    assert data["status"] == "sent" and data["timestamp"] == 5
    assert "could not be saved" in data["warning"]


@respx.mock
@pytest.mark.asyncio
async def test_attachment_store_failure_is_a_warning_and_lists_files(broken_store, tmp_path):
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    data = json.loads(await run("send_attachment", {"recipient": DM, "path": str(a_file(tmp_path))}))
    assert "could not be saved" in data["warning"] and data["files"][0]["name"] == "a.pdf"


@respx.mock
@pytest.mark.asyncio
async def test_scheduled_job_is_sent_even_if_the_store_cannot_save(broken_store, reset_client):
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    _store_mod.add_scheduled_message("m", datetime.now() - timedelta(minutes=1), recipient=DM)
    results = await reset_client.process_scheduled_messages()
    assert results[0]["status"] == "sent"


@respx.mock
@pytest.mark.asyncio
async def test_edit_store_failure_after_send_is_a_warning(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(_store_mod, "update_message_body", boom)
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 6}))
    data = json.loads(await run("edit_message", {"recipient": DM, "target_timestamp": 5, "message": "new"}))
    assert data["status"] == "message edited" and "could not be saved" in data["warning"]


# ── 7. a connection that breaks mid-send ─────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ReadError("boom"), httpx.RemoteProtocolError("closed")])
async def test_broken_connection_during_send_says_it_may_have_gone_out(error):
    route = respx.post(DAEMON_URL).mock(side_effect=error)
    text = await run("send_message", {"recipient": DM, "message": "m"})
    assert text.startswith("Error:")
    assert "may have been sent" in text and "before retrying" in text
    assert route.call_count == 1  # never retried: that could deliver it twice


@respx.mock
@pytest.mark.asyncio
async def test_broken_connection_during_a_read_makes_no_such_claim():
    respx.post(DAEMON_URL).mock(side_effect=httpx.ReadError("boom"))
    text = await run("list_devices", {})
    assert text.startswith("Error:") and "may have been sent" not in text


# ── 8. recipient and group_id together ───────────────────────────────────────

BOTH = [
    ("react_to_message", {"target_author": DM, "target_timestamp": 1, "emoji": "\U0001f44d"}),
    ("edit_message", {"target_timestamp": 1, "message": "new"}),
    ("pin_message", {"target_author": DM, "target_timestamp": 1}),
    ("unpin_message", {"target_author": DM, "target_timestamp": 1}),
    ("create_poll", {"question": "q", "options": ["a", "b"]}),
    ("vote_poll", {"target_author": DM, "target_timestamp": 1, "votes": [0]}),
    ("terminate_poll", {"target_author": DM, "target_timestamp": 1}),
    ("set_expiration_timer", {"expiration_seconds": 60}),
]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", BOTH)
async def test_recipient_and_group_id_together_are_refused(name, arguments):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run(name, {**arguments, "recipient": DM, "group_id": GROUP})
    assert not route.called
    assert text.startswith("Error:") and "not both" in text


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", BOTH)
async def test_one_target_still_works(name, arguments):
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    assert not (await run(name, {**arguments, "recipient": DM})).startswith("Error:")


# ── 9. options that only make sense together ─────────────────────────────────

BAD_PAIRS = [
    ({"quote_timestamp": 5}, "quote_author"),
    ({"quote_timestamp": 5, "quote_message": "q"}, "quote_author"),
    ({"quote_author": DM}, "quote_timestamp"),
    ({"quote_message": "q"}, "quote_author"),
    ({"preview_title": "t"}, "preview_url"),
    ({"preview_description": "d"}, "preview_url"),
    ({"preview_image": "/tmp/x.png"}, "preview_url"),
    ({"story_author": DM}, "story_timestamp"),
    ({"story_timestamp": 5}, "story_author"),
]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("extra,partner", BAD_PAIRS)
@pytest.mark.parametrize("name,base", [
    ("send_message", {"recipient": DM, "message": "m"}),
    ("send_group_message", {"group_id": GROUP, "message": "m"}),
])
async def test_dependent_option_without_its_partner_is_refused(name, base, extra, partner):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run(name, {**base, **extra})
    assert not route.called
    assert text.startswith("Error:") and partner in text


@respx.mock
@pytest.mark.asyncio
async def test_end_session_with_a_message_is_refused():
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_message", {"recipient": DM, "message": "hello", "end_session": True})
    assert not route.called
    assert text.startswith("Error:") and "end_session" in text


@respx.mock
@pytest.mark.asyncio
async def test_complete_quote_preview_and_story_options_still_work():
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_message", {
        "recipient": DM, "message": "m", "quote_author": DM, "quote_timestamp": 3, "quote_message": "q",
        "preview_url": "https://example.org", "preview_title": "t",
        "story_author": DM, "story_timestamp": 4,
    })
    assert json.loads(text)["status"] == "sent"
    sent = params_of(route)
    assert sent["quoteTimestamp"] == 3 and sent["previewTitle"] == "t" and sent["storyTimestamp"] == 4


# ── 10. attachment metadata must match the files ─────────────────────────────

@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["attachment_dimensions", "attachment_blurhash"])
async def test_metadata_count_must_match_the_deduped_files(tmp_path, key):
    first, second = a_file(tmp_path), a_file(tmp_path, "b.pdf")
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_group_attachment", {
        "group_id": GROUP, "paths": [str(first), str(second), str(first)], key: ["1x1", "2x2", "3x3"],
    })
    assert not route.called
    assert text.startswith("Error:") and key in text


@respx.mock
@pytest.mark.asyncio
async def test_metadata_matching_the_files_is_sent(tmp_path):
    first, second = a_file(tmp_path), a_file(tmp_path, "b.pdf")
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    await run("send_group_attachment", {
        "group_id": GROUP, "paths": [str(first), str(second)], "attachment_dimensions": ["1x1", "2x2"],
    })
    assert params_of(route)["attachmentDimensions"] == ["1x1", "2x2"]


# ── 11. send_story, trailing newlines, empty group ───────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_story_checks_that_the_file_exists(tmp_path):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_story", {"path": str(tmp_path / "gone.png")})
    assert not route.called
    assert text.startswith("Error:") and "gone.png" in text


@respx.mock
@pytest.mark.asyncio
async def test_story_refuses_a_folder(tmp_path):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_story", {"path": str(tmp_path)})
    assert not route.called and text.startswith("Error:")


@respx.mock
@pytest.mark.asyncio
async def test_story_with_an_empty_group_id_is_refused_not_posted_to_my_story(tmp_path):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_story", {"path": str(a_file(tmp_path, "s.png")), "group_id": ""})
    assert not route.called and text.startswith("Error:") and "group_id" in text


@respx.mock
@pytest.mark.asyncio
async def test_story_result_lists_the_file(tmp_path):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    data = json.loads(await run("send_story", {"path": str(a_file(tmp_path, "s.png", 9))}))
    assert params_of(route)["attachment"].endswith("s.png")
    assert data["files"] == [{"name": "s.png", "bytes": 9}]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", [
    ("send_message", {"message": "m"}),
    ("send_sticker", {"pack_id": "a", "sticker_id": 1}),
    ("send_attachment", {"path": "/tmp/x"}),
])
async def test_numbers_with_a_trailing_newline_are_refused(name, arguments):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run(name, {**arguments, "recipient": DM + "\n"})
    assert not route.called
    assert text.startswith("Error:") and "E.164" in text


# ── 12. calls that would change nothing ──────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", [
    ("update_profile", {}),
    ("update_configuration", {}),
    ("update_group", {"group_id": GROUP}),
    ("update_group", {"group_id": GROUP, "add_members": []}),
])
async def test_nothing_to_change_is_an_error(name, arguments):
    route = respx.post(DAEMON_URL).mock(return_value=reply({}))
    text = await run(name, arguments)
    assert not route.called
    assert text.startswith("Error:") and "nothing to change" in text.lower()


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", [
    ("update_group", {"group_id": GROUP, "reset_link": "true"}),
    ("react_to_message", {"recipient": DM, "target_author": DM, "target_timestamp": 1,
                          "emoji": "\U0001f44d", "remove": "true"}),
    ("update_configuration", {"read_receipts": "false"}),
])
async def test_text_instead_of_true_false_is_a_type_error(name, arguments):
    route = respx.post(DAEMON_URL).mock(return_value=reply({}))
    text = await run(name, arguments)
    assert not route.called
    assert text.startswith("Error:") and "true or false" in text


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("options", [["a"], ["a", "a"], ["a", ""], ["a", "  "], [1, 2], "ab", None])
async def test_poll_options_must_be_two_distinct_texts(options):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("create_poll", {"recipient": DM, "question": "q", "options": options})
    assert not route.called and text.startswith("Error:")


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["", "   ", 5])
async def test_poll_question_must_be_text(question):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("create_poll", {"recipient": DM, "question": question, "options": ["a", "b"]})
    assert not route.called and text.startswith("Error:")


@respx.mock
@pytest.mark.asyncio
async def test_poll_result_echoes_what_was_sent():
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    data = json.loads(await run("create_poll", {"recipient": DM, "question": "Lunch?", "options": ["a", "b"]}))
    assert data["question"] == "Lunch?" and data["options"] == ["a", "b"]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"add_members": DM},
    {"add_members": [DM, ""]},
    {"remove_members": [5]},
    {"add_admins": "x"},
    {"add_members": [DM], "remove_members": [DM]},
    {"add_admins": [DM], "remove_admins": [DM]},
    {"ban_members": [DM], "unban_members": [DM]},
])
async def test_update_group_member_lists_are_checked(arguments):
    route = respx.post(DAEMON_URL).mock(return_value=reply({}))
    text = await run("update_group", {"group_id": GROUP, **arguments})
    assert not route.called and text.startswith("Error:")


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("members", [DM, None, [""], [DM, 5]])
async def test_create_group_members_must_be_a_list_of_texts(members):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"id": "x"}))
    text = await run("create_group", {"name": "g", "members": members})
    assert not route.called and text.startswith("Error:")


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["", "   "])
async def test_edit_message_needs_text(message):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("edit_message", {"recipient": DM, "target_timestamp": 1, "message": message})
    assert not route.called and text.startswith("Error:")


@respx.mock
@pytest.mark.asyncio
async def test_solo_group_with_no_members_is_allowed():
    route = respx.post(DAEMON_URL).mock(return_value=reply({"groupId": "NEW=="}))
    data = json.loads(await run("create_group", {"name": "me only", "members": []}))
    assert data["status"] == "group created" and params_of(route)["member"] == []


# ── review: identifiers survive a partial delivery ───────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_partial_create_group_says_the_group_exists_and_gives_its_id():
    partial = {"groupId": "NEWGROUP==", "timestamp": 7, "results": PARTIAL["results"]}
    respx.post(DAEMON_URL).mock(return_value=reply(partial))
    text = await run("create_group", {"name": "g", "members": [DM, OTHER]})
    assert text.startswith("Error:")
    assert "NEWGROUP==" in text and "was created" in text and "do not create it again" in text.lower()


@respx.mock
@pytest.mark.asyncio
async def test_partial_poll_keeps_the_timestamp_needed_to_vote_or_close():
    respx.post(DAEMON_URL).mock(return_value=reply(PARTIAL))
    text = await run("create_poll", {"group_id": GROUP, "question": "q", "options": ["a", "b"]})
    assert "timestamp=1700000000000" in text


@respx.mock
@pytest.mark.asyncio
async def test_partial_edit_updates_the_stored_body_like_a_full_one():
    respx.post(DAEMON_URL).mock(side_effect=[reply({"timestamp": 5}), reply(PARTIAL)])
    await run("send_message", {"recipient": DM, "message": "old"})
    text = await run("edit_message", {"recipient": DM, "target_timestamp": 5, "message": "new"})
    assert text.startswith("Error:") and "Do not resend" in text
    assert [row[1] for row in stored_rows(f"recipient = '{DM}'")] == ["new"]


# ── review: odd answers from the daemon after a send ─────────────────────────

ODD_ANSWERS = [
    httpx.Response(200, content=b""),
    httpx.Response(200, content=b"null"),
    httpx.Response(200, content=b"[]"),
    httpx.Response(200, content=b"<html>oops</html>"),
    httpx.Response(502, content=b"bad gateway"),
    httpx.Response(500, json={"error": "boom"}),
]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ODD_ANSWERS)
async def test_unusable_answer_to_a_send_says_it_may_have_been_sent(answer):
    route = respx.post(DAEMON_URL).mock(return_value=answer)
    text = await run("send_message", {"recipient": DM, "message": "m"})
    assert text.startswith("Error:") and "Unexpected error" not in text
    assert "may have been sent" in text and "before retrying" in text
    assert route.call_count == 1


@respx.mock
@pytest.mark.asyncio
async def test_undecodable_answer_to_a_send_says_it_may_have_been_sent():
    respx.post(DAEMON_URL).mock(side_effect=httpx.DecodingError("bad gzip"))
    text = await run("send_message", {"recipient": DM, "message": "m"})
    assert "may have been sent" in text and "Unexpected error" not in text


@respx.mock
@pytest.mark.asyncio
async def test_unusable_answer_to_a_read_makes_no_such_claim():
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, content=b""))
    text = await run("list_devices", {})
    assert text.startswith("Error:") and "may have been sent" not in text


# ── review: null means "not given" ───────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_story_allow_replies_null_keeps_replies_on(tmp_path):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    await run("send_story", {"path": str(a_file(tmp_path, "s.png")), "allow_replies": None})
    assert "noReplies" not in params_of(route)


@respx.mock
@pytest.mark.asyncio
async def test_story_allow_replies_false_still_turns_replies_off(tmp_path):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    await run("send_story", {"path": str(a_file(tmp_path, "s.png")), "allow_replies": False})
    assert params_of(route)["noReplies"] is True


@respx.mock
@pytest.mark.asyncio
async def test_required_option_given_as_null_is_missing_not_false():
    route = respx.post(DAEMON_URL).mock(return_value=reply({}))
    text = await run("send_message_request_response", {"sender": DM, "accept": None})
    assert not route.called and "Missing required parameter(s): accept" in text


@respx.mock
@pytest.mark.asyncio
async def test_null_for_an_undeclared_name_is_still_refused():
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_message", {"recipient": DM, "message": "m", "Tool": None})
    assert not route.called and "unknown argument" in text


# ── review: a failed bookkeeping write never means "failed" or "send again" ──

def _age_claims():
    with _store_mod._db() as conn:
        conn.execute("UPDATE scheduled_messages SET claimed_at = 0")


def _job_status(job_id):
    return next(j for j in _store_mod.list_scheduled_messages(include_done=True) if j["id"] == job_id)["status"]


@respx.mock
@pytest.mark.asyncio
async def test_job_stays_unresent_when_it_cannot_be_marked_sent(monkeypatch, reset_client):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    first = _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=2), recipient=DM)
    second = _store_mod.add_scheduled_message("two", datetime.now() - timedelta(minutes=1), recipient=DM)
    real = _store_mod.mark_scheduled_sent
    calls = []

    def flaky(row_id):
        calls.append(row_id)
        if row_id == first:
            raise RuntimeError("database is locked")
        real(row_id)

    monkeypatch.setattr(_store_mod, "mark_scheduled_sent", flaky)
    results = await reset_client.process_scheduled_messages()
    assert [r["status"] for r in results] == ["sent", "sent"]
    assert "could not be marked" in results[0]["warning"]
    assert route.call_count == 2  # each message went out exactly once
    jobs = {j["id"]: j["status"] for j in _store_mod.list_scheduled_messages(include_done=True)}
    assert jobs[first] != "failed" and jobs[second] == "sent"
    again = await reset_client.process_scheduled_messages()
    assert route.call_count == 2 and all(r["id"] != first for r in again)
    # the 15-minute sweep must not turn a delivered job into a failed one either
    _age_claims()
    await reset_client.process_scheduled_messages()
    assert _job_status(first) == "sending"
    assert route.call_count == 2


@respx.mock
@pytest.mark.asyncio
async def test_a_failing_failure_mark_does_not_skip_later_jobs(monkeypatch, reset_client):
    respx.post(DAEMON_URL).mock(side_effect=[reply({"results": [
        {"recipientAddress": {"number": DM}, "type": "UNREGISTERED_FAILURE"}]}), reply({"timestamp": 5})])
    _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=2), recipient=DM)
    second = _store_mod.add_scheduled_message("two", datetime.now() - timedelta(minutes=1), recipient=DM)

    def boom(*_args):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(_store_mod, "mark_scheduled_failed", boom)
    results = await reset_client.process_scheduled_messages()
    assert [r["status"] for r in results] == ["failed", "sent"] and results[1]["id"] == second


# ── second review ────────────────────────────────────────────────────────────

def _break_mark(monkeypatch, job_id):
    real = _store_mod.mark_scheduled_sent

    def flaky(row_id):
        if row_id == job_id:
            raise RuntimeError("database is locked")
        real(row_id)

    monkeypatch.setattr(_store_mod, "mark_scheduled_sent", flaky)
    return real


@respx.mock
@pytest.mark.asyncio
async def test_unmarked_sent_job_is_marked_sent_on_the_next_run_before_the_sweep(monkeypatch, reset_client):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    job = _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=1), recipient=DM)
    real = _break_mark(monkeypatch, job)
    await reset_client.process_scheduled_messages()
    monkeypatch.setattr(_store_mod, "mark_scheduled_sent", real)  # the database recovers
    _age_claims()
    await reset_client.process_scheduled_messages()
    assert _job_status(job) == "sent"
    assert route.call_count == 1


@respx.mock
@pytest.mark.asyncio
async def test_sweep_skips_a_job_known_to_be_sent_even_if_it_still_cannot_be_marked(monkeypatch, reset_client):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    job = _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=1), recipient=DM)
    _break_mark(monkeypatch, job)
    await reset_client.process_scheduled_messages()
    _age_claims()
    results = await reset_client.process_scheduled_messages()
    assert _job_status(job) == "sending" and route.call_count == 1
    assert all(r["status"] != "failed" for r in results)


@respx.mock
@pytest.mark.asyncio
async def test_a_failing_claim_does_not_lose_results_already_collected(monkeypatch, reset_client):
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    first = _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=2), recipient=DM)
    second = _store_mod.add_scheduled_message("two", datetime.now() - timedelta(minutes=1), recipient=DM)
    real = _store_mod.claim_scheduled_message

    def claim(row_id):
        if row_id == second:
            raise RuntimeError("database is locked")
        return real(row_id)

    monkeypatch.setattr(_store_mod, "claim_scheduled_message", claim)
    results = await reset_client.process_scheduled_messages()
    assert [(r["id"], r["status"]) for r in results] == [(first, "sent"), (second, "failed")]
    assert "not sent" in results[1]["error"] and _job_status(second) == "pending"


# ── second review: group creation and wording ────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_create_group_where_every_member_fails_says_the_group_may_exist():
    failed = {"groupId": "NEW==", "results": [{"recipientAddress": {"number": DM}, "type": "UNREGISTERED_FAILURE"}]}
    respx.post(DAEMON_URL).mock(return_value=reply(failed))
    text = await run("create_group", {"name": "g", "members": [DM]})
    assert text.startswith("Error:") and "may already have been created" in text
    assert "list_groups" in text and "NEW==" in text


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", [
    ("create_group", {"name": "g", "members": [DM]}),
    ("leave_group", {"group_id": GROUP}),
    ("send_read_receipt", {"sender": DM, "timestamps": [1]}),
])
async def test_server_error_on_a_non_message_call_does_not_talk_about_messages(name, arguments):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(500, content=b"boom"))
    text = await run(name, arguments)
    assert "may have been applied" in text and "delivered twice" not in text and "message" not in text.lower()


@respx.mock
@pytest.mark.asyncio
async def test_timeout_on_a_message_still_warns_about_a_duplicate():
    respx.post(DAEMON_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    text = await run("send_message", {"recipient": DM, "message": "m"})
    assert "delivered twice" in text


# ── second review: malformed mentions ────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("mentions,missing", [
    ([{"start": 0, "author": DM}], "length"),
    ([{"length": 2, "author": DM}], "start"),
    ([{"start": 0, "length": 2}], "author"),
    (["@bob"], "start"),
    ([{"start": "0", "length": 2, "author": DM}], "start"),
])
async def test_malformed_mentions_name_the_missing_key(mentions, missing):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_group_message", {"group_id": GROUP, "message": "hi @bob", "mentions": mentions})
    assert not route.called
    assert text.startswith("Error:") and missing in text and "Unexpected error" not in text


@respx.mock
@pytest.mark.asyncio
async def test_malformed_quote_mentions_are_refused():
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    text = await run("send_message", {
        "recipient": DM, "message": "m", "quote_author": DM, "quote_timestamp": 3,
        "quote_mentions": [{"start": 0, "author": DM}],
    })
    assert not route.called and "length" in text


# ── third review ─────────────────────────────────────────────────────────────

async def _tick(scheduler):
    scheduler._next_run = 0.0
    await scheduler.tick()


@pytest.fixture
def watch(reset_client, monkeypatch):
    from signal_mcp.cli import _WatchScheduler

    async def alive():
        return True

    monkeypatch.setattr(reset_client, "_daemon_alive", alive)
    return _WatchScheduler(reset_client, quiet=False)


@respx.mock
@pytest.mark.asyncio
async def test_watch_sweep_does_not_fail_a_delivered_job_that_could_not_be_marked(watch, monkeypatch):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    job = _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=1), recipient=DM)
    _break_mark(monkeypatch, job)
    await _tick(watch)  # sent; marking fails
    _age_claims()  # 16 minutes later, nothing else is due
    await _tick(watch)
    assert _job_status(job) == "sending" and route.call_count == 1


@respx.mock
@pytest.mark.asyncio
async def test_watch_marks_the_job_sent_once_the_database_recovers_even_if_nothing_is_due(watch, monkeypatch):
    route = respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    job = _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=1), recipient=DM)
    real = _break_mark(monkeypatch, job)
    await _tick(watch)
    monkeypatch.setattr(_store_mod, "mark_scheduled_sent", real)
    _age_claims()
    await _tick(watch)
    assert _job_status(job) == "sent" and route.call_count == 1


@respx.mock
@pytest.mark.asyncio
async def test_a_job_marked_fine_gets_no_warning_because_an_older_one_is_unmarked(monkeypatch, reset_client):
    respx.post(DAEMON_URL).mock(return_value=reply({"timestamp": 5}))
    first = _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=2), recipient=DM)
    _break_mark(monkeypatch, first)
    await reset_client.process_scheduled_messages()
    second = _store_mod.add_scheduled_message("two", datetime.now() - timedelta(minutes=1), recipient=DM)
    results = await reset_client.process_scheduled_messages()
    assert [r["id"] for r in results] == [second] and "warning" not in results[0]


@respx.mock
@pytest.mark.asyncio
async def test_watch_log_says_when_delivery_is_not_confirmed(watch, capsys):
    respx.post(DAEMON_URL).mock(return_value=reply(None))
    _store_mod.add_scheduled_message("one", datetime.now() - timedelta(minutes=1), recipient=DM)
    await _tick(watch)
    assert "not confirmed" in capsys.readouterr().err

"""An empty string on a numeric argument means "not given"; an empty profile name is refused."""
import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
import respx

import signal_mcp.server as _server_mod
import signal_mcp.store as _store_mod
from signal_mcp.config import DAEMON_URL
from signal_mcp.server import TOOLS
from tests.test_silent_success import DM, params_of, reply, reset_client, run  # noqa: F401

@pytest.fixture(autouse=True)
def no_daemon(reset_client, monkeypatch):  # noqa: F811 - the shared noop takes no force=
    async def noop(**kwargs):
        pass

    monkeypatch.setattr(reset_client, "ensure_daemon", noop)


_NUMERIC = [
    (tool.name, key, key in tool.input_schema.get("required", []))
    for tool in TOOLS
    for key, spec in tool.input_schema.get("properties", {}).items()
    if spec.get("type") in ("integer", "number")
]


@pytest.mark.parametrize("name,arguments", [
    ("list_conversations", {"limit": ""}),
    ("get_unread", {"limit": ""}),
    ("get_conversation", {"recipient": DM, "limit": "", "offset": ""}),
    ("search_messages", {"query": "x", "limit": "", "offset": ""}),
    ("export_messages", {"limit": ""}),
    ("prune_store", {"days": ""}),
    ("get_conversation", {"recipient": DM, "limit": None}),
    ("get_unread", {"limit": None}),
])
@respx.mock
async def test_empty_or_null_number_means_default(name, arguments):
    respx.post(DAEMON_URL).mock(return_value=reply([]))
    out = await run(name, arguments)
    assert not out.startswith("Error"), out
    expected = {k: v for k, v in arguments.items() if v not in (None, "")}
    assert out == await run(name, expected)


@pytest.mark.parametrize("value", ["", "  "])
@respx.mock
async def test_receive_with_empty_numbers_uses_defaults(value):
    route = respx.post(DAEMON_URL).mock(return_value=reply([]))
    out = await run("receive_messages", {"timeout": value, "max_messages": value})
    assert not out.startswith("Error"), out
    sent = [r for r in (c.request.read() for c in route.calls) if b'"receive"' in r]
    assert b'"timeout":5' in sent[0].replace(b" ", b"")
    assert b"maxMessages" not in sent[0]


@respx.mock
async def test_numeric_strings_reach_signal_cli_as_numbers():
    route = respx.post(DAEMON_URL).mock(return_value=reply([]))
    out = await run("receive_messages", {"timeout": "2", "max_messages": "5"})
    assert not out.startswith("Error"), out
    sent = [r for r in (c.request.read() for c in route.calls) if b'"receive"' in r]
    assert b'"maxMessages":5' in sent[0].replace(b" ", b"")


@pytest.mark.parametrize("name,key", [(n, k) for n, k, _ in _NUMERIC])
async def test_non_numeric_string_names_the_argument(name, key):
    out = await run(name, {key: "abc"})
    assert out.startswith(f"Error: {key} must be"), out


@pytest.mark.parametrize("name,key", [(n, k) for n, k, required in _NUMERIC if required])
async def test_empty_required_number_is_reported_missing(name, key):
    schema = next(t for t in TOOLS if t.name == name).input_schema
    filler = {"string": "x", "integer": 1, "number": 1, "boolean": True, "array": ["x"]}
    arguments = {k: filler[schema["properties"][k]["type"]] for k in schema["required"]}
    out = await run(name, {**arguments, key: ""})
    assert out.startswith("Error: Missing required parameter(s):") and key in out, out


@pytest.mark.parametrize("arguments", [
    {"name": ""}, {"name": "  "}, {"given_name": ""}, {"name": "Bob", "given_name": " "},
    {"name": "", "about": "hi"},
])
@pytest.mark.parametrize("confirm", [False, True])
@respx.mock(assert_all_called=False)
async def test_blank_profile_name_is_refused_and_nothing_sent(arguments, confirm, monkeypatch, respx_mock):
    monkeypatch.setattr(_server_mod, "_CONFIRM_SENDS", confirm)
    route = respx_mock.post(DAEMON_URL).mock(return_value=reply({}))
    out = await run("update_profile", arguments)
    assert out.startswith("Error:") and "name cannot be empty" in out, out
    assert not route.called


@pytest.mark.parametrize("key,param", [
    ("about", "about"), ("about_emoji", "aboutEmoji"), ("family_name", "familyName"),
])
@respx.mock
async def test_other_profile_fields_can_still_be_cleared(key, param):
    route = respx.post(DAEMON_URL).mock(return_value=reply({}))
    out = await run("update_profile", {key: ""})
    assert not out.startswith("Error"), out
    assert params_of(route)[param] == ""


@respx.mock
async def test_first_use_of_a_new_store_from_parallel_threads(tmp_path, monkeypatch):
    """get_conversation reads and counts in two threads; on a new database both set up the schema."""
    respx.post(DAEMON_URL).mock(return_value=reply([]))
    for i in range(60):
        monkeypatch.setattr(_store_mod, "DB_PATH", tmp_path / f"{i}.db")
        _store_mod._thread_local.conn = None
        # fresh threads, so no thread still holds a connection to the previous database
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(4))
        out = await run("get_conversation", {"recipient": DM, "limit": "5"})
        assert not out.startswith("Error"), f"run {i}: {out}"

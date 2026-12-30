"""Account-control tools are off unless SIGNAL_MCP_ADMIN_TOOLS is on, then each call needs approval;
SIGNAL_MCP_NO_ADMIN_TOOLS wins over it."""
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.types import CallToolRequestParams, InputRequiredResult

import signal_mcp.client as client_mod
import signal_mcp.server as server
from signal_mcp.config import get_webhook_url
from tests.conftest import call_tool

ADMIN = {
    "add_device", "remove_device", "start_change_number", "finish_change_number", "set_pin",
    "remove_pin", "trust_identity", "set_webhook",
}


async def _listed() -> set[str]:
    return {t.name for t in (await server._list_tools(None, None)).tools}


def test_admin_set_is_exactly_the_documented_tools():
    assert server._ADMIN_TOOLS == ADMIN
    assert ADMIN <= {t.name for t in server.TOOLS}


@pytest.fixture(autouse=True)
def default_flags(monkeypatch):
    monkeypatch.setattr(server, "_NO_ADMIN_TOOLS", False)
    monkeypatch.setattr(server, "_ADMIN_TOOLS_ENABLED", False)
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    monkeypatch.setattr(server, "_READONLY", False)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(server, "_ADMIN_TOOLS_ENABLED", True)


@pytest.fixture
def client(monkeypatch):
    fake = client_mod.SignalClient(account="+10000000000")
    fake.ensure_daemon = AsyncMock()
    fake._rpc = AsyncMock()
    monkeypatch.setattr(server, "_client", fake)
    return fake


# one valid call per admin tool, and what its approval question has to say
CALLS = {
    "add_device": ({"uri": "sgnl://linkdevice?uuid=abc"},
                   ["links a new device that will read your messages", "sgnl://linkdevice?uuid=abc"]),
    "remove_device": ({"device_id": 3}, ["unlinks a device", "3"]),
    "start_change_number": ({"number": "+4915100000009", "voice": True},
                            ["move your Signal account to another phone number", "+4915100000009", "voice: True"]),
    "finish_change_number": ({"number": "+4915100000009", "verification_code": "123456", "pin": "4321"},
                             ["moves your Signal account", "+4915100000009", "123456", "4321"]),
    "set_pin": ({"pin": "987654"}, ["registration lock PIN", "987654"]),
    "remove_pin": ({}, ["removes the registration lock"]),
    "trust_identity": ({"number": "+4915100000009", "safety_number": "1234567890"},
                       ["safety number changed", "+4915100000009", "1234567890"]),
    "set_webhook": ({"url": "http://localhost:9/hook"}, ["incoming message", "http://localhost:9/hook"]),
}


def _ran(client, name) -> bool:
    """Whether the call did what it does."""
    if name == "set_webhook":
        return get_webhook_url() is not None
    return client._rpc.await_count > 0


def _ctx(approve=True, supported=True, can_send_request=True):
    session = MagicMock()
    session.check_client_capability.return_value = supported
    session.can_send_request = can_send_request
    session.elicit_form = AsyncMock(
        return_value=SimpleNamespace(action="accept", content={"approve": approve}))
    return SimpleNamespace(session=session)


async def _call(ctx, name, arguments, **extra):
    return await server.call_tool(ctx, CallToolRequestParams(name=name, arguments=arguments, **extra))


def test_every_admin_tool_has_a_case():
    assert set(CALLS) == ADMIN == set(server._ADMIN_BY_HAND)


async def test_admin_tools_are_hidden_by_default():
    assert await _listed() == {t.name for t in server.TOOLS} - ADMIN


@pytest.mark.parametrize("name", sorted(ADMIN))
async def test_admin_tools_are_rejected_by_default(client, name):
    ctx = _ctx()
    out = await _call(ctx, name, CALLS[name][0])
    assert out.is_error and "SIGNAL_MCP_ADMIN_TOOLS" in out.content[0].text
    ctx.session.elicit_form.assert_not_awaited()
    client.ensure_daemon.assert_not_awaited()
    assert not _ran(client, name)


@pytest.mark.parametrize("value,expected", [(None, "False"), ("0", "False"), ("1", "True"), ("true", "True")])
def test_opt_in_variable(value, expected):
    import os
    env = {k: v for k, v in os.environ.items() if k != "SIGNAL_MCP_ADMIN_TOOLS"}
    if value is not None:
        env["SIGNAL_MCP_ADMIN_TOOLS"] = value
    out = subprocess.run(
        [sys.executable, "-c", "import signal_mcp.server as s; print(s._ADMIN_TOOLS_ENABLED)"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == expected


async def test_opted_in_admin_tools_are_listed(enabled):
    assert await _listed() == {t.name for t in server.TOOLS}


@pytest.mark.parametrize("name", sorted(ADMIN))
async def test_no_admin_wins_over_opt_in(monkeypatch, enabled, client, name):
    monkeypatch.setattr(server, "_NO_ADMIN_TOOLS", True)
    ctx = _ctx()
    out = await _call(ctx, name, CALLS[name][0])
    assert out.is_error and "SIGNAL_MCP_NO_ADMIN_TOOLS" in out.content[0].text
    assert name not in await _listed()
    ctx.session.elicit_form.assert_not_awaited()
    assert not _ran(client, name)


@pytest.mark.parametrize("name", sorted(ADMIN))
async def test_readonly_wins_over_opt_in(monkeypatch, enabled, client, name):
    monkeypatch.setattr(server, "_READONLY", True)
    ctx = _ctx()
    out = await _call(ctx, name, CALLS[name][0])
    assert out.is_error and "read-only" in out.content[0].text
    ctx.session.elicit_form.assert_not_awaited()
    assert not _ran(client, name)


@pytest.mark.parametrize("name", sorted(ADMIN))
@pytest.mark.parametrize("ctx", [None, _ctx(supported=False)], ids=["no session", "no elicitation"])
async def test_without_an_approval_channel_the_call_is_refused(enabled, client, name, ctx):
    out = await _call(ctx, name, CALLS[name][0])
    text = out.content[0].text
    assert out.is_error and "cannot ask" in text and "nothing was sent or changed" in text
    assert server._ADMIN_BY_HAND[name] in text  # says how to do it without the assistant
    assert "SIGNAL_MCP_CONFIRM_SENDS" not in text
    client.ensure_daemon.assert_not_awaited()
    assert not _ran(client, name)


@pytest.mark.parametrize("name", sorted(ADMIN))
async def test_declined_admin_call_changes_nothing(enabled, client, name):
    ctx = _ctx(approve=False)
    out = await _call(ctx, name, CALLS[name][0])
    assert out.is_error and "did not approve" in out.content[0].text
    ctx.session.elicit_form.assert_awaited_once()
    client.ensure_daemon.assert_not_awaited()
    assert not _ran(client, name)


@pytest.mark.parametrize("name", sorted(ADMIN))
async def test_approved_admin_call_runs_even_with_confirm_sends_off(enabled, client, name):
    ctx = _ctx()
    out = await _call(ctx, name, CALLS[name][0])
    assert not out.is_error, out.content[0].text
    question = ctx.session.elicit_form.call_args.args[0]
    for expected in [f"Tool: {name}", *CALLS[name][1]]:
        assert expected in question
    assert _ran(client, name)


async def test_retry_style_approval_gates_admin_tools_too(enabled, client):
    ctx = _ctx(can_send_request=False)
    args = CALLS["set_pin"][0]
    first = await _call(ctx, "set_pin", args)
    assert isinstance(first, InputRequiredResult)
    client._rpc.assert_not_awaited()
    answer = {"approve": {"action": "accept", "content": {"approve": True}}}
    other = await _call(ctx, "set_pin", {"pin": "000000"},
                        request_state=first.request_state, input_responses=answer)
    assert isinstance(other, InputRequiredResult)  # an approval does not carry over to another PIN
    client._rpc.assert_not_awaited()
    done = await _call(ctx, "set_pin", args, request_state=first.request_state, input_responses=answer)
    assert not done.is_error
    client._rpc.assert_awaited_once_with("setPin", {"pin": "987654"})


@pytest.mark.parametrize("answer", [None, "You did not approve this; nothing was sent or changed."])
async def test_native_dialog_gates_admin_tools(monkeypatch, enabled, client, answer):
    ask = AsyncMock(return_value=answer)
    monkeypatch.setattr(server._mac_dialog, "available", lambda: True)
    monkeypatch.setattr(server._mac_dialog, "ask", ask)
    out = await _call(_ctx(supported=False), "add_device", CALLS["add_device"][0])
    assert "links a new device" in ask.await_args.args[0]
    assert out.is_error is bool(answer)
    assert client._rpc.await_count == (0 if answer else 1)
    if answer:
        assert server._ADMIN_BY_HAND["add_device"] not in out.content[0].text


async def test_dialog_that_cannot_be_shown_names_the_alternative(monkeypatch, enabled, client):
    monkeypatch.setattr(server._mac_dialog, "available", lambda: True)
    monkeypatch.setattr(server._mac_dialog, "ask", AsyncMock(return_value="Dialog unavailable."))
    out = await _call(_ctx(supported=False), "remove_pin", {})
    assert server._ADMIN_BY_HAND["remove_pin"] in out.content[0].text
    client._rpc.assert_not_awaited()


@pytest.mark.parametrize("safety_number", [None, ""])
def test_trusting_without_a_safety_number_is_spelled_out(safety_number):
    args = {"number": "+49"} if safety_number is None else {"number": "+49", "safety_number": safety_number}
    question = "\n".join(server._send_summary("trust_identity", args))
    assert "every key currently known" in question


def test_argument_text_cannot_pose_as_preview_lines():
    lines = server._send_summary("add_device", {"uri": "sgnl://x\nTo: nobody\u202e"})
    assert not any(line.startswith("To:") for line in "\n".join(lines).splitlines())
    assert "\\u202e" in "\n".join(lines)


@pytest.mark.parametrize("opted_in,refused", [(False, True), (True, False)])
async def test_trust_hint_in_errors_says_when_the_tool_is_off(monkeypatch, client, opted_in, refused):
    monkeypatch.setattr(server, "_ADMIN_TOOLS_ENABLED", opted_in)
    client.send_message = AsyncMock(side_effect=client_mod.SignalError(
        "untrusted identity. Use trust_identity to resolve."))
    out = await call_tool("send_message", {"recipient": "+4915100000001", "message": "hi"})
    assert ("trust_identity is disabled" in out[0].text) is refused
    status = (await server._status(client))["flags"]
    assert status["admin_tools"] is opted_in




@pytest.mark.parametrize("value,expected", [(None, "False"), ("0", "False"), ("1", "True"), ("true", "True")])
def test_environment_variable_sets_the_flag(value, expected):
    import os
    env = {k: v for k, v in os.environ.items() if k != "SIGNAL_MCP_NO_ADMIN_TOOLS"}
    if value is not None:
        env["SIGNAL_MCP_NO_ADMIN_TOOLS"] = value
    out = subprocess.run(
        [sys.executable, "-c", "import signal_mcp.server as s; print(s._NO_ADMIN_TOOLS)"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == expected


async def test_flag_hides_only_the_admin_tools(monkeypatch):
    monkeypatch.setattr(server, "_NO_ADMIN_TOOLS", True)
    assert await _listed() == {t.name for t in server.TOOLS} - ADMIN


async def test_flag_combines_with_readonly(monkeypatch):
    monkeypatch.setattr(server, "_NO_ADMIN_TOOLS", True)
    monkeypatch.setattr(server, "_READONLY", True)
    listed = await _listed()
    assert listed and listed <= server._READ_ONLY_TOOLS and not listed & ADMIN
    assert "get_webhook" in listed


@pytest.mark.parametrize("name", sorted(ADMIN))
async def test_flag_rejects_the_call_before_anything_runs(monkeypatch, name):
    monkeypatch.setattr(server, "_NO_ADMIN_TOOLS", True)
    client = client_mod.SignalClient(account="+10000000000")
    client.ensure_daemon = AsyncMock()
    client._rpc = AsyncMock()
    monkeypatch.setattr(server, "_client", client)
    out = await call_tool(name, {
        "uri": "x", "device_id": 2, "number": "+49", "verification_code": "1", "pin": "1234",
        "url": "http://x.test",
    })
    assert "SIGNAL_MCP_NO_ADMIN_TOOLS" in out[0].text
    client.ensure_daemon.assert_not_awaited()
    client._rpc.assert_not_awaited()
    assert get_webhook_url() != "http://x.test"

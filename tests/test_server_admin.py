"""SIGNAL_MCP_NO_ADMIN_TOOLS hides and rejects account-control tools; off by default."""
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

import signal_mcp.client as client_mod
import signal_mcp.server as server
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


async def test_admin_tools_stay_enabled_by_default(monkeypatch):
    monkeypatch.setattr(server, "_NO_ADMIN_TOOLS", False)
    assert ADMIN <= await _listed()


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
    from signal_mcp.config import get_webhook_url
    assert get_webhook_url() != "http://x.test"

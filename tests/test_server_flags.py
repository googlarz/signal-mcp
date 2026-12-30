"""The server's on/off variables: common spellings count, anything else fails closed and stops serve()."""
import json
import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

import signal_mcp.server as server

FLAGS = {
    "SIGNAL_MCP_READONLY": "_READONLY",
    "SIGNAL_MCP_CONFIRM_SENDS": "_CONFIRM_SENDS",
    "SIGNAL_MCP_ADMIN_TOOLS": "_ADMIN_TOOLS_ENABLED",
    "SIGNAL_MCP_NO_ADMIN_TOOLS": "_NO_ADMIN_TOOLS",
}
# what an unreadable value must mean: the restrictive side
SAFE = {"_READONLY": True, "_CONFIRM_SENDS": True, "_ADMIN_TOOLS_ENABLED": False, "_NO_ADMIN_TOOLS": True}


def _imported(value: str | None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in FLAGS}
    if value is not None:
        env.update({name: value for name in FLAGS})
    code = ("import json, signal_mcp.server as s; "
            f"print(json.dumps({{n: getattr(s, n) for n in {list(FLAGS.values())}}}))")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@pytest.mark.parametrize("value", ["1", "true", "YES", "on", "On", "y", "Y", "enabled", "enable", "1 ", " true\n"])
def test_every_common_spelling_of_on(value):
    assert _imported(value) == dict.fromkeys(FLAGS.values(), True)


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no", "n", "disabled", " 0 "])
def test_every_common_spelling_of_off(value):
    assert _imported(value) == dict.fromkeys(FLAGS.values(), False)


@pytest.mark.parametrize("value", ["2", "maybe", "ture", "1;", "yes please"])
def test_unknown_value_imports_and_means_the_restrictive_side(value):
    assert _imported(value) == SAFE


@pytest.mark.parametrize("name", sorted(FLAGS))
async def test_serve_stops_with_one_line_and_exit_code_2(name):
    env = {k: v for k, v in os.environ.items() if k not in FLAGS}
    env[name] = "maybe\nnot a second line"
    # init_db is the first thing serve() does otherwise: make sure nothing gets that far
    code = ("import asyncio, signal_mcp.server as s\n"
            "def stop(*a): raise SystemExit('serve started')\n"
            "s._store.init_db = stop\n"
            "asyncio.run(s.serve())\n")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 2, out.stderr
    assert out.stdout == ""
    assert len(out.stderr.strip().splitlines()) == 1 and name in out.stderr


async def test_serve_goes_on_when_every_flag_is_readable(monkeypatch):
    assert server._FLAG_ERRORS == []
    started = MagicMock(side_effect=RuntimeError("serve started"))
    monkeypatch.setattr(server._store, "init_db", started)
    with pytest.raises(RuntimeError, match="serve started"):
        await server.serve()

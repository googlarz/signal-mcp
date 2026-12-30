"""The CLI and the server must read every on/off SIGNAL_MCP_* variable the same way."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import signal_mcp.cli as cli_mod
import signal_mcp.config as config
import signal_mcp.server as server

# every on/off variable, with the side an unreadable value falls to
FLAGS = {
    "SIGNAL_MCP_READONLY": True,
    "SIGNAL_MCP_CONFIRM_SENDS": True,
    "SIGNAL_MCP_ADMIN_TOOLS": False,
    "SIGNAL_MCP_NO_ADMIN_TOOLS": True,
    "SIGNAL_MCP_SEND_SCHEDULED": False,
}
ON = ["1", "true", "TRUE", "True", "yes", "Yes", "on", "ON", "y", "Y", "enabled", "enable", " 1 ", "1\n", "\ton"]
OFF = ["", " ", "0", "false", "False", "no", "NO", "off", "n", "disabled", "disable", " off "]
UNKNOWN = ["2", "-1", "maybe", "tru", "yess", "1.0", "o n", "enabled=1", "tak", "ja", "'1'"]
CASES = [(v, True) for v in ON] + [(v, False) for v in OFF] + [(v, None) for v in UNKNOWN]


@pytest.mark.parametrize("name", FLAGS)
@pytest.mark.parametrize("value,meaning", CASES)
def test_cli_and_server_agree(monkeypatch, name, value, meaning):
    safe = FLAGS[name]
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(server, "_FLAG_ERRORS", [])
    expected = safe if meaning is None else meaning
    assert cli_mod._flag_or(name, if_unknown=safe) is expected
    assert server._flag(name, safe) is expected
    assert bool(server._FLAG_ERRORS) is (meaning is None)


@pytest.mark.parametrize("value", ["Y", " enable ", "off", "maybe"])
def test_a_fresh_server_and_the_watcher_read_confirm_sends_alike(monkeypatch, value):
    monkeypatch.setenv("SIGNAL_MCP_CONFIRM_SENDS", value)
    out = subprocess.run(
        [sys.executable, "-c",
         "import json, signal_mcp.server as s, signal_mcp.cli as c; "
         "print(json.dumps([s._CONFIRM_SENDS, c._WatchScheduler(None, quiet=True)._confirm_sends]))"],
        capture_output=True, text=True, env=dict(os.environ), check=True,
    )
    in_server, in_watcher = json.loads(out.stdout)
    assert in_server is in_watcher


def test_no_module_reads_an_on_off_variable_by_hand():
    """Every mention of one next to environ/getenv would be a second parser."""
    by_hand = re.compile(r"(environ|getenv)[^\n]*(%s)\b" % "|".join(FLAGS))
    package = Path(config.__file__).parent
    assert [f"{p.name}: {m.group(0)}" for p in package.glob("*.py") for m in by_hand.finditer(p.read_text())] == []


def test_the_list_above_is_every_on_off_variable():
    """A new SIGNAL_MCP_* name must be classed here: a switch (FLAGS) or a value."""
    values = {"SIGNAL_MCP_SEND_ROOTS", "SIGNAL_MCP_WEBHOOK", "SIGNAL_MCP_WEBHOOK_HOSTS"}
    package = Path(config.__file__).parent
    named = {n for p in package.glob("*.py") for n in re.findall(r"SIGNAL_MCP_[A-Z_]*[A-Z]", p.read_text())}
    assert named - values == set(FLAGS)

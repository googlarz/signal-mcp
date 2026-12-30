"""Hints, refusals and documented commands that have to match what the code now allows."""

from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

import signal_mcp.client as client_mod
import signal_mcp.server as server
from signal_mcp.cli import cli

ROOT = Path(__file__).parent.parent


@pytest.mark.parametrize("error", ["Untrusted identity", "unverified identity", "identity key mismatch"])
def test_identity_errors_say_how_to_trust_without_the_admin_tools(error):
    text = client_mod._enhance_error(error)
    assert "signal-cli -a ACCOUNT trust NUMBER -v SAFETY_NUMBER" in text
    assert "SIGNAL_MCP_ADMIN_TOOLS=1" in text


@pytest.mark.parametrize("url", [
    "https://example.com/hook", "ftp://localhost/hook", "http://user@localhost/hook", "not a url",
])
def test_set_webhook_refuses_what_would_never_be_posted_to(url, monkeypatch):
    monkeypatch.delenv("SIGNAL_MCP_WEBHOOK_HOSTS", raising=False)
    monkeypatch.delenv("SIGNAL_MCP_WEBHOOK", raising=False)
    with patch("signal_mcp.config.set_webhook_url") as save:
        result = CliRunner().invoke(cli, ["set-webhook", url])
    assert result.exit_code == 1 and "Nothing was changed" in result.output
    save.assert_not_called()


def test_set_webhook_takes_a_listed_host_and_says_who_else_needs_the_listing(monkeypatch):
    monkeypatch.setenv("SIGNAL_MCP_WEBHOOK_HOSTS", "example.com")
    with patch("signal_mcp.config.set_webhook_url") as save:
        result = CliRunner().invoke(cli, ["set-webhook", "https://example.com/hook"])
    assert result.exit_code == 0, result.output
    assert "watch service" in result.output
    save.assert_called_once_with("https://example.com/hook")


@pytest.mark.parametrize("name", ["Dockerfile", "docker-compose.yml"])
def test_documented_link_command_runs_signal_cli(name):
    line = next(line for line in (ROOT / name).read_text().splitlines() if 'link --name' in line)
    assert "--entrypoint signal-cli signal-mcp link" in line


def test_run_scheduled_description_names_the_pending_result():
    tool = next(t for t in server.TOOLS if t.name == "run_scheduled_messages")
    assert "status: 'pending'" in tool.description

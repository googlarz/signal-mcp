"""The seams shared by the 1.45.0 work packages: flags, staging folder, name source,
read marking, receive errors and the receive entry point."""

import inspect
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from signal_mcp import client as client_mod
from signal_mcp import config
from signal_mcp.cli import _WatchScheduler, cli
from signal_mcp.models import Contact


@pytest.mark.parametrize("value", ["1", "true", "YES", "on", "Y", "enabled", "enable", "1 "])
def test_env_flag_on(monkeypatch, value):
    monkeypatch.setenv("SIGNAL_MCP_X", value)
    assert config.env_flag("SIGNAL_MCP_X") is True


@pytest.mark.parametrize("value", ["", "  ", "0", "false", "No", "off", "n", "disabled", "disable"])
def test_env_flag_off(monkeypatch, value):
    monkeypatch.setenv("SIGNAL_MCP_X", value)
    assert config.env_flag("SIGNAL_MCP_X", default=True) is False


def test_env_flag_unset_gives_default(monkeypatch):
    monkeypatch.delenv("SIGNAL_MCP_X", raising=False)
    assert config.env_flag("SIGNAL_MCP_X") is False
    assert config.env_flag("SIGNAL_MCP_X", default=True) is True


def test_env_flag_refuses_unknown(monkeypatch):
    monkeypatch.setenv("SIGNAL_MCP_X", "maybe")
    with pytest.raises(ValueError, match="SIGNAL_MCP_X"):
        config.env_flag("SIGNAL_MCP_X")


def test_watch_unknown_confirm_sends_means_on(monkeypatch, capsys):
    monkeypatch.setenv("SIGNAL_MCP_CONFIRM_SENDS", "maybe")
    scheduler = _WatchScheduler(None, quiet=True)
    assert scheduler._confirm_sends is True
    assert "SIGNAL_MCP_CONFIRM_SENDS" in capsys.readouterr().err


@pytest.mark.parametrize("value,expected", [("on", True), ("Y", True), ("1 ", True), ("maybe", False)])
def test_watch_send_scheduled_env(monkeypatch, value, expected):
    monkeypatch.setenv("SIGNAL_MCP_SEND_SCHEDULED", value)
    with patch("signal_mcp.cli.SignalClient") as client_class, patch("signal_mcp.cli._WatchScheduler") as scheduler, \
            patch("signal_mcp.desktop.SIGNAL_DB") as db, patch("signal_mcp.cli.is_service_installed", return_value=False):
        db.exists.return_value = False
        client = client_class.return_value.__aenter__.return_value
        client.receive_direct = AsyncMock(side_effect=KeyboardInterrupt)
        result = CliRunner().invoke(cli, ["receive", "--watch"])
    assert scheduler.called is expected
    assert ("SIGNAL_MCP_SEND_SCHEDULED" in result.stderr) is (value == "maybe")


def test_staged_file_is_sendable(tmp_path):
    staged = config.STAGING_DIR / "abc" / "photo.jpg"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"x")
    assert config.validate_send_path(str(staged)) == staged.resolve()


@pytest.mark.parametrize("relative", ["photo.jpg", "a/b/photo.jpg", "a/missing.jpg", "a/.hidden", "a"])
def test_other_staging_paths_are_refused(monkeypatch, tmp_path, relative):
    monkeypatch.setattr(config, "STAGING_DIR", tmp_path / ".staging")
    for name in ("photo.jpg", "a/b/photo.jpg", "a/.hidden"):
        path = config.STAGING_DIR / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    with pytest.raises(ValueError):
        config.validate_send_path(str(config.STAGING_DIR / relative))


def test_link_in_staging_does_not_widen_the_roots(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "STAGING_DIR", tmp_path / ".staging")
    secret = tmp_path / ".secret"
    secret.write_bytes(b"x")
    (config.STAGING_DIR / "a").mkdir(parents=True)
    (config.STAGING_DIR / "a" / "link").symlink_to(secret)
    with pytest.raises(ValueError):
        config.validate_send_path(str(config.STAGING_DIR / "a" / "link"))


def test_ensure_staging_dir_is_owner_only():
    config.STAGING_DIR.mkdir(parents=True, mode=0o755)
    assert config.ensure_staging_dir() == config.STAGING_DIR
    assert config.STAGING_DIR.stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_name_source(monkeypatch):
    monkeypatch.setattr(client_mod, "_contact_cache", {})
    monkeypatch.setattr(client_mod, "_contact_cache_loaded", False)
    monkeypatch.setattr(client_mod._store, "get_conversation_names", lambda _t: {"+4": "Desk"})
    saved = [
        Contact(number="+1", uuid="u1", name="Anna"),
        Contact(number="+2", nick_name="Bo"),
        Contact(number="+3", given_name="Self", family_name="Chosen"),
        Contact(number="+5"),
    ]
    everyone = saved + [Contact(number="+6", given_name="Stranger")]
    client = client_mod.SignalClient(account="+100")
    client.list_contacts = AsyncMock(side_effect=lambda all_recipients=False, **_: everyone if all_recipients else saved)
    await client._ensure_contact_cache()
    got = {i: client.name_source(i) for i in ("+1", "u1", "+2", "+3", "+4", "+5", "+6", "+9")}
    assert got == {"+1": "contact", "u1": "contact", "+2": "contact", "+3": "profile",
                   "+4": "profile", "+5": None, "+6": "profile", "+9": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("mark_read", [True, False])
async def test_get_conversation_mark_read(monkeypatch, mark_read):
    message = type("M", (), {"id": "1", "is_read": False, "sender": "+2"})()
    monkeypatch.setattr(client_mod._store, "get_conversation", lambda *a, **k: [message])
    marked = []
    monkeypatch.setattr(client_mod._store, "mark_as_read", marked.extend)
    await client_mod.SignalClient(account="+100").get_conversation("+2", mark_read=mark_read)
    assert marked == (["1"] if mark_read else [])
    assert message.is_read is mark_read


@pytest.mark.parametrize("name", ["DaemonUnreachableError", "DaemonAutoReceiveError", "ReceiveBusyError"])
def test_receive_errors(name):
    assert issubclass(getattr(client_mod, name), client_mod.SignalError)


@pytest.mark.asyncio
async def test_receive_is_a_stub():
    params = inspect.signature(client_mod.SignalClient.receive).parameters
    assert [(n, p.default) for n, p in params.items() if n not in ("self", "ignore_flags")] == [
        ("timeout", 5), ("max_messages", None), ("wait_for_lock", 0.0)]
    assert params["ignore_flags"].kind is inspect.Parameter.VAR_KEYWORD
    with pytest.raises(NotImplementedError):
        await client_mod.SignalClient(account="+100").receive()

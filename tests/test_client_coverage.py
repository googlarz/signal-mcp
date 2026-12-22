"""Coverage tests for signal_mcp/client.py — uncovered lines."""

import asyncio
import json
import shutil
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

import signal_mcp.client as client_mod
import signal_mcp.store as _store_mod
from signal_mcp.client import SignalCliNotFoundError, SignalClient, SignalError
from signal_mcp.config import DAEMON_URL
from signal_mcp.models import Contact, Group, Message, SendResult


def rpc_ok(result) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def rpc_err(message: str, code: int = -1) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": message}}


@pytest.fixture(autouse=True)
def reset_store(monkeypatch, tmp_path):
    monkeypatch.setattr(_store_mod, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(_store_mod, "_initialized_paths", set())
    if getattr(_store_mod._thread_local, "conn", None) is not None:
        _store_mod._thread_local.conn.close()
        _store_mod._thread_local.conn = None


@pytest.fixture(autouse=True)
def reset_caches(monkeypatch):
    monkeypatch.setattr(client_mod, "_contact_cache", {})
    monkeypatch.setattr(client_mod, "_contact_cache_loaded", False)
    monkeypatch.setattr(client_mod, "_contact_cache_at", 0.0)
    monkeypatch.setattr(client_mod, "_group_cache", {})
    monkeypatch.setattr(client_mod, "_group_cache_loaded", False)
    monkeypatch.setattr(client_mod, "_group_cache_at", 0.0)


@pytest.fixture(autouse=True)
def isolate_receive_lock(monkeypatch, tmp_path):
    """Keep the real background watcher from short-circuiting daemon tests."""
    monkeypatch.setattr(client_mod, "RECEIVE_LOCK_FILE", tmp_path / "receive.lock")
    monkeypatch.setattr(client_mod, "is_service_installed", lambda: False)


@pytest.fixture
def client():
    return SignalClient(account="+10000000000")


@pytest.mark.asyncio
async def test_ensure_daemon_returns_when_service_installed(client, monkeypatch):
    monkeypatch.setattr(client_mod, "is_service_installed", lambda: True)
    with patch.object(client, "_daemon_alive", new_callable=AsyncMock) as alive:
        await client.ensure_daemon()
    alive.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_daemon_signal_cli_missing_names_path(client, monkeypatch):
    """launchd's bare PATH has no signal-cli: say so, and show the PATH searched."""
    monkeypatch.setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    with patch.object(client, "_daemon_alive", AsyncMock(return_value=False)), \
         patch("signal_mcp.client.subprocess.Popen", side_effect=FileNotFoundError(2, "No such file", "signal-cli")), \
         patch("signal_mcp.client.save_daemon_pid") as save_pid:
        with pytest.raises(SignalCliNotFoundError) as exc:
            await client.ensure_daemon(force=True)
    assert str(exc.value).startswith("signal-cli not found on PATH (/usr/bin:/bin:/usr/sbin:/sbin)")
    assert "signal-mcp install-service" in str(exc.value)
    save_pid.assert_not_called()


# ── account property lazy init ────────────────────────────────────────────────

def test_account_lazy_init():
    """SignalClient without account calls detect_account on first access."""
    c = SignalClient()
    with patch("signal_mcp.client.detect_account", return_value="+49test"):
        assert c.account == "+49test"


# ── close() / __aenter__ / __aexit__ ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_close_cancels_background_tasks():
    c = SignalClient(account="+10000000000")
    task = asyncio.create_task(asyncio.sleep(100))
    c._background_tasks.append(task)
    await c.close()
    assert task.cancelled()
    assert c._background_tasks == []


@pytest.mark.asyncio
async def test_context_manager():
    async with SignalClient(account="+1test") as c:
        assert c is not None


# ── _daemon_alive ─────────────────────────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_daemon_alive_true(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200))
    result = await client._daemon_alive()
    assert result is True


@respx.mock
@pytest.mark.asyncio
async def test_daemon_alive_false_on_connect_error(client):
    respx.post(DAEMON_URL).mock(side_effect=httpx.ConnectError("refused"))
    result = await client._daemon_alive()
    assert result is False


# ── prewarm / _start_watchdog ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_prewarm_starts_watchdog(client):
    with patch.object(client, "ensure_daemon", new_callable=AsyncMock) as mock_ed, \
         patch.object(client, "_start_watchdog") as mock_sw:
        await client.prewarm()
        mock_sw.assert_called_once()


@pytest.mark.asyncio
async def test_start_watchdog_idempotent(client):
    """Calling _start_watchdog twice only creates one watchdog task."""
    async def _run():
        client._start_watchdog()
        initial_count = len([t for t in client._background_tasks
                              if getattr(t, "_is_watchdog", False)])
        client._start_watchdog()
        second_count = len([t for t in client._background_tasks
                            if getattr(t, "_is_watchdog", False)])
        assert initial_count == 1
        assert second_count == 1
        # Cancel so we don't leak
        for t in list(client._background_tasks):
            t.cancel()
        if client._background_tasks:
            await asyncio.gather(*client._background_tasks, return_exceptions=True)

    await _run()


# ── watchdog ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_watchdog_returns_on_cancelled():
    """watchdog() returns cleanly when CancelledError is raised."""
    c = SignalClient(account="+1test")

    async def _sleep_raise(*args, **kwargs):
        raise asyncio.CancelledError()

    with patch("signal_mcp.client.asyncio.sleep", side_effect=_sleep_raise):
        await c.watchdog()  # should return without raising


@pytest.mark.asyncio
async def test_watchdog_calls_ensure_daemon_when_dead():
    """watchdog calls ensure_daemon when daemon is not alive."""
    c = SignalClient(account="+1test")
    sleep_calls = []

    async def _sleep(secs):
        sleep_calls.append(secs)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError()

    with patch("signal_mcp.client.asyncio.sleep", side_effect=_sleep), \
         patch.object(c, "_daemon_alive", new_callable=AsyncMock, return_value=False), \
         patch.object(c, "ensure_daemon", new_callable=AsyncMock) as mock_ed:
        await c.watchdog()
        mock_ed.assert_called()


@pytest.mark.asyncio
async def test_watchdog_swallows_exception():
    """watchdog swallows non-CancelledError exceptions and continues."""
    c = SignalClient(account="+1test")
    call_count = [0]

    async def _sleep(secs):
        call_count[0] += 1
        if call_count[0] >= 2:
            raise asyncio.CancelledError()

    async def _alive():
        raise RuntimeError("boom")

    with patch("signal_mcp.client.asyncio.sleep", side_effect=_sleep), \
         patch.object(c, "_daemon_alive", side_effect=_alive):
        await c.watchdog()  # should not raise RuntimeError


# ── send_group_message with quote ────────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_send_group_message_with_quote(client):
    captured = {}

    def capture_request(request, route):
        captured["body"] = request.content
        return httpx.Response(200, json=rpc_ok({"timestamp": 5555}))

    respx.post(DAEMON_URL).mock(side_effect=capture_request)
    await client.send_group_message(
        "grp123==", "hi",
        quote_author="+1999", quote_timestamp=9999
    )
    import json as _json
    body = _json.loads(captured["body"])
    params = body["params"]
    assert params.get("quoteAuthor") == "+1999"
    assert params.get("quoteTimestamp") == 9999


# ── send_group_attachment with view_once ────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_send_group_attachment_view_once(client, tmp_path):
    att_file = tmp_path / "img.jpg"
    att_file.write_bytes(b"fake-image")

    captured = {}

    def capture_request(request, route):
        import json as _json
        captured["body"] = _json.loads(request.content)
        return httpx.Response(200, json=rpc_ok({"timestamp": 7777}))

    respx.post(DAEMON_URL).mock(side_effect=capture_request)
    await client.send_group_attachment("grp==", str(att_file), view_once=True)
    assert captured["body"]["params"].get("viewOnce") is True


# ── _parse_envelope without dataMessage ──────────────────────────────────────

def test_parse_envelope_no_data_message(client):
    """Envelope with no dataMessage (and no other known message types) returns None at line 569."""
    envelope = {
        "envelope": {
            "source": "+1999",
            "sourceNumber": "+1999",
            "timestamp": 1000000,
            # No dataMessage, no receiptMessage, no typingMessage, no syncMessage
        }
    }
    result = client._parse_envelope(envelope)
    assert result is None


def test_parse_envelope_typing_message(client):
    """Typing indicator envelope returns None at line 541."""
    envelope = {
        "envelope": {
            "source": "+1999",
            "timestamp": 1000000,
            "typingMessage": {"action": "STARTED"},
        }
    }
    result = client._parse_envelope(envelope)
    assert result is None


# ── _parse_attachments shutil.copy2 success ──────────────────────────────────

def test_parse_attachments_copy_success(client, tmp_path):
    """The file signal-cli downloaded (named by attachment id) is copied into the
    attachments dir; "filename" is only the sender's original name, never a path."""
    src_dir = tmp_path / "signal-cli-attachments"
    src_dir.mkdir()
    (src_dir / "abc123.jpg").write_bytes(b"binary-data")
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()

    with patch("signal_mcp.client.ensure_attachment_dir", return_value=dest_dir), \
         patch("signal_mcp.client.SIGNAL_CLI_ATTACHMENTS_DIR", src_dir):
        attachments = client._parse_attachments({
            "attachments": [
                {"id": "abc123.jpg", "filename": "holiday.jpg", "contentType": "image/jpeg"}
            ]
        })

    assert len(attachments) == 1
    assert attachments[0].local_path == str(dest_dir / "abc123.jpg")
    assert (dest_dir / "abc123.jpg").read_bytes() == b"binary-data"
    assert attachments[0].filename == "holiday.jpg"
    assert attachments[0].id == "abc123.jpg"


def test_parse_attachments_missing_source_keeps_none_local_path(client, tmp_path):
    with patch("signal_mcp.client.ensure_attachment_dir", return_value=tmp_path), \
         patch("signal_mcp.client.SIGNAL_CLI_ATTACHMENTS_DIR", tmp_path / "nope"):
        att = client._parse_attachments({"attachments": [{"id": "gone.png", "contentType": "image/png"}]})[0]
    assert att.local_path is None
    assert att.id == "gone.png"


def test_parse_attachments_id_cannot_escape_dirs(client, tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (tmp_path / "secret.txt").write_text("x")
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    with patch("signal_mcp.client.ensure_attachment_dir", return_value=dest_dir), \
         patch("signal_mcp.client.SIGNAL_CLI_ATTACHMENTS_DIR", src_dir):
        att = client._parse_attachments({"attachments": [{"id": "../secret.txt", "contentType": "text/plain"}]})[0]
    assert att.local_path is None
    assert not (dest_dir / "secret.txt").exists()


# ── _ensure_contact_cache happy path ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_contact_cache_populates(client):
    contact = Contact(number="+1999", name="Alice")
    with patch.object(client, "list_contacts", new_callable=AsyncMock,
                      return_value=[contact]):
        await client._ensure_contact_cache()
    assert client_mod._contact_cache.get("+1999") == "Alice"
    assert client_mod._contact_cache_loaded is True


# ── _ensure_contact_cache merges Signal Desktop names ────────────────────────

@pytest.mark.asyncio
async def test_ensure_contact_cache_fills_gap_with_desktop_name(client):
    """A contact signal-cli doesn't know at all should still get a name if
    Signal Desktop (via import_desktop/sync_desktop) has one on file."""
    _store_mod.save_conversation("uuid-only-1", "Bob (from Desktop)", "direct")
    with patch.object(client, "list_contacts", new_callable=AsyncMock, return_value=[]):
        await client._ensure_contact_cache()
    assert client_mod._contact_cache.get("uuid-only-1") == "Bob (from Desktop)"


@pytest.mark.asyncio
async def test_ensure_contact_cache_signal_cli_name_wins_over_desktop(client):
    """A real name already known to signal-cli (or manually set via
    update_contact) must never be overwritten by a Desktop-sourced name."""
    _store_mod.save_conversation("+1999", "Alice (Desktop's guess)", "direct")
    contact = Contact(number="+1999", name="Alice Curated")
    with patch.object(client, "list_contacts", new_callable=AsyncMock,
                      return_value=[contact]):
        await client._ensure_contact_cache()
    assert client_mod._contact_cache.get("+1999") == "Alice Curated"


@pytest.mark.asyncio
async def test_ensure_contact_cache_desktop_name_fills_unnamed_signal_cli_contact(client):
    """A signal-cli contact with no name set has display_name == its own
    number — that counts as a gap the Desktop name should still fill."""
    _store_mod.save_conversation("+1999", "Alice (from Desktop)", "direct")
    contact = Contact(number="+1999")  # no name/profile_name set
    with patch.object(client, "list_contacts", new_callable=AsyncMock,
                      return_value=[contact]):
        await client._ensure_contact_cache()
    assert client_mod._contact_cache.get("+1999") == "Alice (from Desktop)"


@pytest.mark.asyncio
async def test_ensure_contact_cache_ignores_desktop_group_names(client):
    """Only 'direct' conversation names are merged into the contact cache —
    group names belong in the group cache, not here."""
    _store_mod.save_conversation("grp==", "Some Group", "group")
    with patch.object(client, "list_contacts", new_callable=AsyncMock, return_value=[]):
        await client._ensure_contact_cache()
    assert "grp==" not in client_mod._contact_cache


# ── _ensure_group_cache failure ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_group_cache_failure_leaves_unloaded(client):
    with patch.object(client, "list_groups", new_callable=AsyncMock,
                      side_effect=SignalError("daemon down")):
        await client._ensure_group_cache()
    assert client_mod._group_cache_loaded is False


@pytest.mark.asyncio
async def test_ensure_group_cache_propagates_non_signal_error(client):
    """A real bug (not a daemon-unavailable SignalError) must not be swallowed."""
    with patch.object(client, "list_groups", new_callable=AsyncMock,
                      side_effect=AttributeError("boom")):
        with pytest.raises(AttributeError):
            await client._ensure_group_cache()


# ── _enrich_message with recipient and group_id ──────────────────────────────

def test_enrich_message_with_recipient(client):
    msg = Message(
        id="1", sender="+1", recipient="+2", body="hi",
        timestamp=datetime.now()
    )
    result = client._enrich_message(msg)
    assert "recipient_name" in result


def test_enrich_message_with_group_id(client):
    msg = Message(
        id="1", sender="+1", group_id="grp==", body="hi",
        timestamp=datetime.now()
    )
    result = client._enrich_message(msg)
    assert "group_name" in result


# ── get_profile fallback ──────────────────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_get_profile_fallback_returns_bare_contact(client):
    """When RPC returns empty list, get_profile returns Contact with just number."""
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok([])))
    result = await client.get_profile("+1999")
    assert result.number == "+1999"


# ── update_profile with avatar_path and remove_avatar ────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_update_profile_avatar_path(client, tmp_path):
    avatar = tmp_path / "avatar.jpg"
    avatar.write_bytes(b"img")
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.update_profile(avatar_path=str(avatar))
    assert "avatar" in captured["body"]["params"]


@respx.mock
@pytest.mark.asyncio
async def test_update_profile_remove_avatar(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.update_profile(remove_avatar=True)
    assert captured["body"]["params"].get("removeAvatar") is True


# ── create_group with description ────────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_create_group_with_description(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok({"groupId": "abc=="}))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.create_group("My Group", ["+1999"], description="A test group")
    assert captured["body"]["params"].get("description") == "A test group"


# ── update_group optional params ─────────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_update_group_optional_params(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.update_group(
        "grp==",
        description="Updated desc",
        remove_members=["+1888"],
        link_mode="enabled",
    )
    params = captured["body"]["params"]
    assert params.get("description") == "Updated desc"
    assert params.get("removeMember") == ["+1888"]
    assert params.get("link") == "enabled"


# ── update_configuration with linkPreviews / unidentifiedDeliveryIndicators ──

@respx.mock
@pytest.mark.asyncio
async def test_update_configuration_link_previews(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.update_configuration(link_previews=True, unidentified_delivery_indicators=False)
    params = captured["body"]["params"]
    assert params.get("linkPreviews") is True
    assert params.get("unidentifiedDeliveryIndicators") is False


# ── get_sticker / upload_sticker_pack fallback (non-dict result) ──────────────

@respx.mock
@pytest.mark.asyncio
async def test_get_sticker_string_result(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok("base64data")))
    result = await client.get_sticker("packid", 1)
    assert result == "base64data"


@respx.mock
@pytest.mark.asyncio
async def test_upload_sticker_pack_string_result(client, tmp_path):
    fake_path = tmp_path / "manifest.json"
    fake_path.write_text('{"stickers": []}')
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok("https://signal.art/pack/abc")))
    result = await client.upload_sticker_pack(str(fake_path))
    assert result == "https://signal.art/pack/abc"


# ── list_accounts non-list fallback ──────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_list_accounts_non_list(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok(None)))
    with pytest.raises(SignalError, match="listAccounts"):
        await client.list_accounts()


# ── update_account with unrestricted_unidentified_sender ─────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_update_account_unrestricted_unidentified_sender(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.update_account(unrestricted_unidentified_sender=True)
    assert captured["body"]["params"].get("unrestrictedUnidentifiedSender") is True


# ── receive_stream exception handler ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_receive_stream_swallows_exception():
    """receive_stream swallows non-Cancelled exceptions and retries.
    CancelledError causes clean return (no re-raise) from receive_stream."""
    c = SignalClient(account="+1test")
    call_count = [0]

    async def mock_receive(**kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            raise Exception("daemon hiccup")
        # Second call: raise CancelledError — receive_stream should return cleanly
        raise asyncio.CancelledError()

    async def mock_sleep(secs):
        pass  # fast

    msgs = []
    with patch.object(c, "receive_messages", side_effect=mock_receive), \
         patch("signal_mcp.client.asyncio.sleep", side_effect=mock_sleep):
        # receive_stream catches CancelledError and returns — no exception propagates
        async for msg in c.receive_stream(poll_interval=0):
            msgs.append(msg)

    # No messages yielded, first exception swallowed, second (CancelledError) caused return
    assert call_count[0] == 2
    assert msgs == []


# ── set_expiration_timer neither recipient nor group_id ───────────────────────

@pytest.mark.asyncio
async def test_set_expiration_timer_raises_without_target(client):
    with pytest.raises(SignalError, match="Either"):
        await client.set_expiration_timer(expiration=60)


# ── pin_message recipient path ────────────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_pin_message_with_recipient(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.pin_message("+1author", 12345, recipient="+1target")
    assert captured["body"]["params"].get("recipient") == ["+1target"]


# ── unpin_message neither / group_id ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_unpin_message_raises_without_target(client):
    with pytest.raises(SignalError, match="Either"):
        await client.unpin_message("+1author", 12345)


@respx.mock
@pytest.mark.asyncio
async def test_unpin_message_with_group_id(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.unpin_message("+1author", 12345, group_id="grp==")
    assert captured["body"]["params"].get("groupId") == "grp=="


# ── get_avatar fallback ───────────────────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_get_avatar_string_result(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok("base64avatardata")))
    result = await client.get_avatar("+1test")
    assert result == "base64avatardata"


# ── create_poll multi_select and recipient ───────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_create_poll_multi_select(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok({"timestamp": 111}))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.create_poll("Q?", ["A", "B"], group_id="grp==", multi_select=True)
    assert "no-multi" not in captured["body"]["params"]  # multi-select is signal-cli's default


@respx.mock
@pytest.mark.asyncio
async def test_create_poll_with_recipient(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok({"timestamp": 222}))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    result = await client.create_poll("Q?", ["A", "B"], recipient="+1999")
    assert captured["body"]["params"].get("recipient") == ["+1999"]
    assert result.recipient == "+1999"


# ── vote_poll neither / recipient ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_vote_poll_raises_without_target(client):
    with pytest.raises(SignalError, match="Either"):
        await client.vote_poll("+1author", 111, votes=[0])


@respx.mock
@pytest.mark.asyncio
async def test_vote_poll_with_recipient(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.vote_poll("+1author", 111, votes=[0], recipient="+1target")
    assert captured["body"]["params"].get("recipient") == ["+1target"]


# ── terminate_poll neither / recipient ────────────────────────────────────────

@pytest.mark.asyncio
async def test_terminate_poll_raises_without_target(client):
    with pytest.raises(SignalError, match="Either"):
        await client.terminate_poll("+1author", 111)


@respx.mock
@pytest.mark.asyncio
async def test_terminate_poll_with_recipient(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.terminate_poll("+1author", 111, recipient="+1target")
    assert captured["body"]["params"].get("recipient") == ["+1target"]


# ── trust_identity with safety_number ────────────────────────────────────────

@respx.mock
@pytest.mark.asyncio
async def test_trust_identity_with_safety_number(client):
    captured = {}

    def capture(request, route):
        import json as _j
        captured["body"] = _j.loads(request.content)
        return httpx.Response(200, json=rpc_ok(None))

    respx.post(DAEMON_URL).mock(side_effect=capture)
    await client.trust_identity("+1test", safety_number="abc123")
    assert captured["body"]["params"].get("verifiedSafetyNumber") == "abc123"


# ── ensure_daemon ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_daemon_fast_path_already_alive(client, monkeypatch):
    """ensure_daemon returns immediately if daemon is already alive."""
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=True))
    popen_mock = MagicMock()
    with patch("signal_mcp.client.subprocess.Popen", popen_mock):
        await client.ensure_daemon()
    popen_mock.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_daemon_starts_when_dead(client, monkeypatch, tmp_path):
    """ensure_daemon spawns signal-cli and polls until alive."""
    import signal_mcp.config as _conf
    monkeypatch.setattr(_conf, "DAEMON_PID_FILE", tmp_path / "daemon.pid")

    # Daemon not alive initially, starts after first poll
    monkeypatch.setattr("signal_mcp.client._daemon_last_ok_at", 0.0)
    alive_calls = [False, False, True]
    alive_iter = iter(alive_calls)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=alive_iter))
    monkeypatch.setattr("signal_mcp.client.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.clear_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.save_daemon_pid", lambda pid: None)

    proc_mock = MagicMock()
    proc_mock.pid = 99999
    with patch("signal_mcp.client.subprocess.Popen", return_value=proc_mock):
        await client.ensure_daemon()


@pytest.mark.asyncio
async def test_ensure_daemon_kills_stale_pid(client, monkeypatch, tmp_path):
    """ensure_daemon terminates stale PID before starting new daemon."""
    monkeypatch.setattr("signal_mcp.client._is_signal_cli_daemon", lambda pid: True)
    import os
    import signal as _signal

    killed = {}

    def fake_kill(pid, sig):
        killed["pid"] = pid
        killed["sig"] = sig

    # Daemon not alive; stale pid 55555 exists; daemon alive after first poll
    monkeypatch.setattr("signal_mcp.client._daemon_last_ok_at", 0.0)
    alive_iter = iter([False, False, True])
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=alive_iter))
    monkeypatch.setattr("signal_mcp.client.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: 55555)
    monkeypatch.setattr("signal_mcp.client.clear_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.save_daemon_pid", lambda pid: None)
    monkeypatch.setattr("signal_mcp.client.os.kill", fake_kill)

    proc_mock = MagicMock()
    proc_mock.pid = 99998
    with patch("signal_mcp.client.subprocess.Popen", return_value=proc_mock):
        await client.ensure_daemon()

    assert killed.get("pid") == 55555


@pytest.mark.asyncio
async def test_ensure_daemon_stale_pid_already_gone(client, monkeypatch):
    """ensure_daemon handles ProcessLookupError when killing stale PID."""
    monkeypatch.setattr("signal_mcp.client._is_signal_cli_daemon", lambda pid: True)
    def fake_kill(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr("signal_mcp.client._daemon_last_ok_at", 0.0)
    alive_iter = iter([False, False, True])
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=alive_iter))
    monkeypatch.setattr("signal_mcp.client.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: 55556)
    monkeypatch.setattr("signal_mcp.client.clear_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.save_daemon_pid", lambda pid: None)
    monkeypatch.setattr("signal_mcp.client.os.kill", fake_kill)

    proc_mock = MagicMock()
    proc_mock.pid = 99997
    with patch("signal_mcp.client.subprocess.Popen", return_value=proc_mock):
        await client.ensure_daemon()  # must not raise


@pytest.mark.asyncio
async def test_ensure_daemon_timeout_raises(client, monkeypatch):
    """ensure_daemon raises SignalError when the daemon never answers within its start window."""
    monkeypatch.setattr("signal_mcp.client._daemon_last_ok_at", 0.0)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    monkeypatch.setattr("signal_mcp.client.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.clear_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.save_daemon_pid", lambda pid: None)

    proc_mock = MagicMock()
    proc_mock.pid = 99996
    proc_mock.poll.return_value = None  # still running, never answering
    ticks = iter(range(0, 10_000))
    monkeypatch.setattr("signal_mcp.client._clock", lambda: float(next(ticks)))  # 1 s per look
    with patch("signal_mcp.client.subprocess.Popen", return_value=proc_mock):
        with pytest.raises(SignalError, match="did not answer within 45 seconds"):
            await client.ensure_daemon()


# ── stop_daemon ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stop_daemon_with_pid_file(client, monkeypatch):
    """stop_daemon sends SIGTERM to pid from file and returns True."""
    monkeypatch.setattr("signal_mcp.client._is_signal_cli_daemon", lambda pid: True)
    killed = {}

    def fake_kill(pid, sig):
        killed["pid"] = pid

    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: 77777)
    monkeypatch.setattr("signal_mcp.client.clear_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.os.kill", fake_kill)

    result = await client.stop_daemon()
    assert result is True
    assert killed["pid"] == 77777


@pytest.mark.asyncio
async def test_stop_daemon_pid_already_gone(client, monkeypatch):
    """stop_daemon handles ProcessLookupError on pid from file, falls through to lsof."""
    monkeypatch.setattr("signal_mcp.client._is_signal_cli_daemon", lambda pid: True)
    def fake_kill(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: 77778)
    monkeypatch.setattr("signal_mcp.client.clear_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.os.kill", fake_kill)
    # lsof returns empty — no port listeners
    lsof_result = MagicMock()
    lsof_result.stdout = ""
    with patch("signal_mcp.client.subprocess.run", return_value=lsof_result):
        result = await client.stop_daemon()
    assert result is False


@pytest.mark.asyncio
async def test_stop_daemon_no_pid_lsof_finds_process(client, monkeypatch):
    """stop_daemon falls back to lsof when no pid file, kills found pid."""
    monkeypatch.setattr("signal_mcp.client._is_signal_cli_daemon", lambda pid: True)
    killed = {}
    kill_calls = []

    def fake_kill(pid, sig):
        kill_calls.append(pid)
        killed["pid"] = pid

    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.os.kill", fake_kill)

    lsof_result = MagicMock()
    lsof_result.stdout = "88888\n"
    with patch("signal_mcp.client.subprocess.run", return_value=lsof_result):
        result = await client.stop_daemon()
    assert result is True
    assert 88888 in kill_calls


@pytest.mark.asyncio
async def test_stop_daemon_lsof_not_found(client, monkeypatch):
    """stop_daemon returns False when lsof is not installed."""
    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: None)

    with patch("signal_mcp.client.subprocess.run", side_effect=FileNotFoundError):
        result = await client.stop_daemon()
    assert result is False


@pytest.mark.asyncio
async def test_stop_daemon_lsof_invalid_pid(client, monkeypatch):
    """stop_daemon skips non-integer lines in lsof output."""
    killed = []

    def fake_kill(pid, sig):
        killed.append(pid)

    monkeypatch.setattr("signal_mcp.client.read_daemon_pid", lambda: None)
    monkeypatch.setattr("signal_mcp.client.os.kill", fake_kill)

    lsof_result = MagicMock()
    lsof_result.stdout = "notanumber\n"
    with patch("signal_mcp.client.subprocess.run", return_value=lsof_result):
        result = await client.stop_daemon()
    assert result is False
    assert killed == []


@pytest.mark.asyncio
async def test_ensure_daemon_second_check_inside_lock(client, monkeypatch):
    """ensure_daemon returns when second _daemon_alive check (inside lock) is True.

    Simulates the double-checked locking path: outer check False (daemon dead),
    then another coroutine starts the daemon while we wait for the lock,
    so the inner re-check returns True.
    """
    # First call: outer fast-path check → False (need to acquire lock)
    # Second call: inner re-check after acquiring lock → True (already started)
    monkeypatch.setattr("signal_mcp.client._daemon_last_ok_at", 0.0)
    alive_results = iter([False, True])
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(side_effect=alive_results))

    popen_mock = MagicMock()
    with patch("signal_mcp.client.subprocess.Popen", popen_mock):
        await client.ensure_daemon()

    # Popen must NOT have been called — the inner re-check found daemon alive
    popen_mock.assert_not_called()


# ── _rpc: per-recipient failures buried in a 200 response ───────────────────

@respx.mock
@pytest.mark.asyncio
async def test_rpc_raises_on_non_success_result_entry(client):
    """A 200 response can still carry a failed per-recipient result — must raise."""
    payload = rpc_ok({
        "timestamp": 1234,
        "results": [
            {"recipientAddress": {"number": "+19999999999"}, "type": "UNREGISTERED_FAILURE"},
        ],
    })
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=payload))
    with pytest.raises(SignalError, match="UNREGISTERED_FAILURE"):
        await client.send_message("+19999999999", "hi")


@respx.mock
@pytest.mark.asyncio
async def test_rpc_succeeds_when_all_results_success(client):
    payload = rpc_ok({
        "timestamp": 1234,
        "results": [{"recipientAddress": {"number": "+19999999999"}, "type": "SUCCESS"}],
    })
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=payload))
    result = await client.send_message("+19999999999", "hi")
    assert result.success is True


# ── receive_direct: subprocess exit code ─────────────────────────────────────

@pytest.mark.asyncio
async def test_receive_direct_raises_on_nonzero_exit(client, monkeypatch):
    monkeypatch.setattr(client, "stop_daemon", AsyncMock(return_value=True))

    proc_mock = MagicMock()
    proc_mock.communicate = AsyncMock(return_value=(b"", b"error: not registered"))
    proc_mock.returncode = 1

    async def fake_sleep(*_a, **_kw):
        return None

    with patch("signal_mcp.client.asyncio.create_subprocess_exec", AsyncMock(return_value=proc_mock)), \
         patch("signal_mcp.client.asyncio.sleep", fake_sleep):
        with pytest.raises(SignalError, match="not registered"):
            await client.receive_direct(timeout=1)


@pytest.mark.asyncio
async def test_receive_direct_kills_a_hung_receive_and_releases_the_lock(client, monkeypatch, tmp_path):
    # `signal-cli receive` waits forever for the config lock when a daemon starts at the same
    # moment; without a deadline the watch service hangs with it.
    monkeypatch.setattr(client, "stop_daemon", AsyncMock(return_value=True))
    monkeypatch.setattr(client_mod, "_RECEIVE_GRACE", 0.05)
    lock = tmp_path / "receive.lock"
    monkeypatch.setattr(client_mod, "RECEIVE_LOCK_FILE", lock)

    async def hang():
        await asyncio.Event().wait()

    proc_mock = MagicMock()
    proc_mock.communicate = hang
    proc_mock.kill = MagicMock()
    proc_mock.wait = AsyncMock(return_value=-9)

    with patch("signal_mcp.client.asyncio.create_subprocess_exec", AsyncMock(return_value=proc_mock)):
        with pytest.raises(SignalError, match="did not finish"):
            await client.receive_direct(timeout=0)

    proc_mock.kill.assert_called_once()
    assert not lock.exists()


@pytest.mark.asyncio
async def test_stale_receive_lock_does_not_block_daemon_start(client, monkeypatch, tmp_path):
    """A receive.lock left by a killed process must not stop ensure_daemon from starting signal-cli."""
    import subprocess
    import sys

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock = tmp_path / "receive.lock"
    lock.write_text(str(dead.pid))
    monkeypatch.setattr(client_mod, "RECEIVE_LOCK_FILE", lock)
    monkeypatch.setattr(client_mod, "is_service_installed", lambda: False)
    monkeypatch.setattr(client_mod, "_daemon_last_ok_at", 0.0)
    monkeypatch.setattr(client, "_daemon_alive", AsyncMock(return_value=False))
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    monkeypatch.setattr(client_mod, "save_daemon_pid", lambda pid: None)
    proc = MagicMock(pid=1)
    proc.poll.return_value = None
    popen = MagicMock(return_value=proc)
    monkeypatch.setattr(client_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(client_mod.asyncio, "sleep", AsyncMock())
    ticks = iter(range(0, 10_000))
    monkeypatch.setattr(client_mod, "_clock", lambda: float(next(ticks)))
    with pytest.raises(SignalError, match="did not answer"):
        await client.ensure_daemon(force=True)  # daemon never answers in this test
    popen.assert_called_once()


@pytest.mark.asyncio
async def test_stop_daemon_only_signals_the_listener(client, monkeypatch):
    """lsof without -sTCP:LISTEN also lists clients connected to the port, e.g. the MCP server."""
    monkeypatch.setattr(client_mod, "read_daemon_pid", lambda: None)
    run = MagicMock(return_value=MagicMock(stdout=""))
    monkeypatch.setattr(client_mod.subprocess, "run", run)
    await client.stop_daemon()
    assert "-sTCP:LISTEN" in run.call_args.args[0]


@pytest.mark.asyncio
async def test_receive_direct_succeeds_on_zero_exit(client, monkeypatch):
    monkeypatch.setattr(client, "stop_daemon", AsyncMock(return_value=True))

    proc_mock = MagicMock()
    proc_mock.communicate = AsyncMock(return_value=(b"", b""))
    proc_mock.returncode = 0

    async def fake_sleep(*_a, **_kw):
        return None

    with patch("signal_mcp.client.asyncio.create_subprocess_exec", AsyncMock(return_value=proc_mock)), \
         patch("signal_mcp.client.asyncio.sleep", fake_sleep):
        result = await client.receive_direct(timeout=1)
    assert result == []


@pytest.mark.asyncio
async def test_receive_direct_signal_cli_missing(client, monkeypatch):
    monkeypatch.setattr(client, "stop_daemon", AsyncMock(return_value=True))

    async def fake_sleep(*_a, **_kw):
        return None

    exec_mock = AsyncMock(side_effect=FileNotFoundError(2, "No such file", "signal-cli"))
    with patch("signal_mcp.client.asyncio.create_subprocess_exec", exec_mock), \
         patch("signal_mcp.client.asyncio.sleep", fake_sleep):
        with pytest.raises(SignalCliNotFoundError, match="signal-cli not found on PATH"):
            await client.receive_direct(timeout=1)
    assert not client_mod.RECEIVE_LOCK_FILE.exists()


# ── _ensure_contact_cache: only SignalError is swallowed ────────────────────

@pytest.mark.asyncio
async def test_ensure_contact_cache_propagates_non_signal_error(client):
    with patch.object(client, "list_contacts", new_callable=AsyncMock,
                      side_effect=KeyError("boom")):
        with pytest.raises(KeyError):
            await client._ensure_contact_cache()


# ── list_contacts / list_groups / list_sticker_packs / get_user_status /
#    list_accounts: unexpected RPC shape raises instead of returning empty ────

@respx.mock
@pytest.mark.asyncio
async def test_list_contacts_raises_on_non_list_result(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok(None)))
    with pytest.raises(SignalError, match="listContacts"):
        await client.list_contacts()


@respx.mock
@pytest.mark.asyncio
async def test_list_groups_raises_on_non_list_result(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok(None)))
    with pytest.raises(SignalError, match="listGroups"):
        await client.list_groups()


@respx.mock
@pytest.mark.asyncio
async def test_list_sticker_packs_raises_on_non_list_result(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok(None)))
    with pytest.raises(SignalError, match="listStickerPacks"):
        await client.list_sticker_packs()


@respx.mock
@pytest.mark.asyncio
async def test_get_user_status_raises_on_non_list_result(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok(None)))
    with pytest.raises(SignalError, match="getUserStatus"):
        await client.get_user_status(["+19999999999"])


@respx.mock
@pytest.mark.asyncio
async def test_create_group_raises_on_non_dict_result(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok([])))
    with pytest.raises(SignalError, match="updateGroup"):
        await client.create_group("Test", ["+19999999999"])


@respx.mock
@pytest.mark.asyncio
async def test_join_group_raises_on_non_dict_result(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok([])))
    with pytest.raises(SignalError, match="joinGroup"):
        await client.join_group("https://signal.group/#abc")


# ── receive_direct: stdout parsing ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_receive_direct_parses_stdout_skips_junk_and_does_not_store_receipts(client, monkeypatch):
    """Blank/non-JSON lines are skipped; data messages are stored, receipts returned but not stored."""
    import json as _json
    monkeypatch.setattr(client, "stop_daemon", AsyncMock(return_value=True))
    lines = [
        _json.dumps({"envelope": {"source": "+13333333333", "dataMessage": {
            "timestamp": 1700000000001, "message": "hi from cli", "attachments": []}}}),
        "",
        "INFO not json at all",
        _json.dumps({"envelope": {"source": "+14444444444", "timestamp": 1700000000002,
                                  "receiptMessage": {"type": "DELIVERY", "timestamps": [1]}}}),
    ]
    proc_mock = MagicMock()
    proc_mock.communicate = AsyncMock(return_value=("\n".join(lines).encode(), b""))
    proc_mock.returncode = 0

    async def fake_sleep(*_a, **_kw):
        return None

    with patch("signal_mcp.client.asyncio.create_subprocess_exec", AsyncMock(return_value=proc_mock)), \
         patch("signal_mcp.client.asyncio.sleep", fake_sleep):
        result = await client.receive_direct(timeout=1)

    assert [m.body for m in result if not m.receipt_type] == ["hi from cli"]
    assert [m.receipt_type for m in result if m.receipt_type] == ["DELIVERY"]
    assert [m.body for m in _store_mod.get_conversation("+13333333333")] == ["hi from cli"]
    assert _store_mod.get_conversation("+14444444444") == []


# ── process_scheduled_messages ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_process_scheduled_messages_routes_sends_and_records_outcomes(client, monkeypatch):
    """Due jobs go to direct/group send; success marks sent, failure marks failed and continues."""
    from datetime import timedelta
    past = datetime.now() - timedelta(minutes=1)
    ok_id = _store_mod.add_scheduled_message("direct hi", past, recipient="+15555555555")
    grp_id = _store_mod.add_scheduled_message("group hi", past, group_id="grp1")
    bad_id = _store_mod.add_scheduled_message("will fail", past, recipient="+16666666666")
    future_id = _store_mod.add_scheduled_message("later", datetime.now() + timedelta(days=1),
                                                 recipient="+15555555555")

    monkeypatch.setattr(client, "ensure_daemon", AsyncMock())

    async def fake_send(recipient, message):
        if recipient == "+16666666666":
            raise SignalError("unregistered user")
        return SendResult(timestamp=111, recipient=recipient, success=True)

    send_msg = AsyncMock(side_effect=fake_send)
    send_grp = AsyncMock(return_value=SendResult(timestamp=222, recipient="grp1", success=True))
    monkeypatch.setattr(client, "send_message", send_msg)
    monkeypatch.setattr(client, "send_group_message", send_grp)

    results = await client.process_scheduled_messages()

    by_id = {r["id"]: r for r in results}
    assert set(by_id) == {ok_id, grp_id, bad_id}  # future job untouched
    assert by_id[ok_id] == {"id": ok_id, "status": "sent", "timestamp": 111}
    assert by_id[grp_id]["status"] == "sent" and by_id[grp_id]["timestamp"] == 222
    assert by_id[bad_id]["status"] == "failed" and "unregistered" in by_id[bad_id]["error"]
    send_grp.assert_awaited_once_with("grp1", "group hi")

    rows = {r["id"]: r for r in _store_mod.list_scheduled_messages(include_done=True)}
    assert rows[ok_id]["status"] == "sent"
    assert rows[grp_id]["status"] == "sent"
    assert rows[bad_id]["status"] == "failed" and "unregistered" in rows[bad_id]["error"]
    assert rows[future_id]["status"] == "pending"
    # Sent/failed jobs are not picked up again on the next run
    assert await client.process_scheduled_messages() == []


# ── get_avatar: signal-cli's GetAvatarCommand reads profile / contact / group-id ──

def _rpc_error(message):
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": message}})


@respx.mock
@pytest.mark.asyncio
async def test_get_avatar_falls_back_from_profile_to_contact(client):
    route = respx.post(DAEMON_URL).mock(side_effect=[
        _rpc_error("Could not find avatar"),
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"data": "CONTACTPIC"}}),
    ])
    assert await client.get_avatar("+19999999999") == "CONTACTPIC"
    sent = [json.loads(c.request.content)["params"] for c in route.calls]
    assert sent == [{"profile": "+19999999999"}, {"contact": "+19999999999"}]


@respx.mock
@pytest.mark.asyncio
async def test_get_avatar_returns_empty_when_neither_exists(client):
    respx.post(DAEMON_URL).mock(return_value=_rpc_error("Could not find avatar"))
    assert await client.get_avatar("+19999999999") == ""


@respx.mock
@pytest.mark.asyncio
async def test_get_avatar_other_errors_are_not_swallowed(client):
    respx.post(DAEMON_URL).mock(return_value=_rpc_error("The user +19999999999 is not registered."))
    with pytest.raises(SignalError, match="not registered"):
        await client.get_avatar("+19999999999")


# ── get_profile reads the real profile from the contact list ─────────────────

@respx.mock
@pytest.mark.asyncio
async def test_get_profile_returns_profile_names_from_contact_list(client):
    route = respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok([
        {"number": "+19999999999", "uuid": "u1", "profile": {"givenName": "Anna", "familyName": "Berg", "about": "hi"}},
        {"number": "+18888888888", "uuid": "u2"},
    ])))
    c = await client.get_profile("+19999999999")
    assert (c.given_name, c.family_name, c.about) == ("Anna", "Berg", "hi")
    assert json.loads(route.calls[0].request.content)["method"] == "listContacts"
    assert json.loads(route.calls[0].request.content)["params"]["allRecipients"] is True


@respx.mock
@pytest.mark.asyncio
async def test_get_sticker_reads_the_data_field_signal_cli_returns(client):
    respx.post(DAEMON_URL).mock(return_value=httpx.Response(200, json=rpc_ok({"data": "WEBPBYTES"})))
    assert await client.get_sticker("pack1", 3) == "WEBPBYTES"


class _FakeProc:
    pid = 123

    def __init__(self):
        self.killed = False
        self.returncode = None

    def kill(self):
        self.killed = True

    async def wait(self):
        return 0


def test_kill_process_tree_windows_taskkill_missing_still_kills(monkeypatch):
    import asyncio
    from signal_mcp import client

    async def boom(*a, **k):
        raise FileNotFoundError("taskkill")

    monkeypatch.setattr(client.os, "name", "nt")
    monkeypatch.setattr(client.asyncio, "create_subprocess_exec", boom)
    proc = _FakeProc()
    asyncio.run(client._kill_process_tree(proc))
    assert proc.killed


def test_kill_process_tree_kills_hung_taskkill_and_proc(monkeypatch):
    import asyncio
    from signal_mcp import client

    class Hung(_FakeProc):
        async def wait(self):
            await asyncio.sleep(60)

    killer = Hung()

    async def fake_exec(*a, **k):
        return killer

    monkeypatch.setattr(client.os, "name", "nt")
    monkeypatch.setattr(client.asyncio, "create_subprocess_exec", fake_exec)
    real_wait_for = asyncio.wait_for
    monkeypatch.setattr(client.asyncio, "wait_for", lambda c, timeout: real_wait_for(c, 0.05))
    proc = _FakeProc()
    asyncio.run(client._kill_process_tree(proc))
    assert killer.killed and proc.killed


def test_kill_process_tree_kills_on_cancel(monkeypatch):
    import asyncio
    from signal_mcp import client

    class Hung(_FakeProc):
        async def wait(self):
            await asyncio.sleep(60)

    async def fake_exec(*a, **k):
        return Hung()

    monkeypatch.setattr(client.os, "name", "nt")
    monkeypatch.setattr(client.asyncio, "create_subprocess_exec", fake_exec)
    proc = _FakeProc()

    async def run():
        t = asyncio.ensure_future(client._kill_process_tree(proc))
        await asyncio.sleep(0.05)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert proc.killed

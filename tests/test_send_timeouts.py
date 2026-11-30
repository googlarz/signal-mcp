"""A timed-out send may already have left: say so, and give uploads time to finish."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import signal_mcp.client as _client_mod
import signal_mcp.store as _store_mod
from signal_mcp.client import SignalClient, SignalError


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(_store_mod, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(_store_mod, "_initialized_paths", set())
    if getattr(_store_mod._thread_local, "conn", None) is not None:
        _store_mod._thread_local.conn.close()
        _store_mod._thread_local.conn = None


@pytest.fixture
def client():
    return SignalClient(account="+10000000000")


def _ok_response(result=None):
    response = MagicMock()
    response.json.return_value = {"result": result if result is not None else {"timestamp": 111}}
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("method", sorted(_client_mod._DELIVERY_METHODS))
@pytest.mark.parametrize("error", [httpx.ReadTimeout(""), httpx.WriteTimeout("")])
async def test_timeout_on_delivery_warns_before_retry(client, monkeypatch, method, error):
    post = AsyncMock(side_effect=error)
    monkeypatch.setattr(client._http, "post", post)

    with pytest.raises(SignalError) as exc:
        await client._rpc(method, {"recipient": ["+15555555555"]})

    text = str(exc.value)
    assert method in text
    assert "may have been sent" in text
    assert "check the conversation before retrying" in text
    post.assert_awaited_once()  # never retried automatically


@pytest.mark.asyncio
async def test_timeout_on_other_method_is_clear_and_does_not_claim_a_send(client, monkeypatch):
    monkeypatch.setattr(client._http, "post", AsyncMock(side_effect=httpx.ReadTimeout("")))

    with pytest.raises(SignalError) as exc:
        await client._rpc("listContacts")

    text = str(exc.value)
    assert "listContacts" in text and "timed out" in text and "10" in text
    assert "may have been sent" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ConnectTimeout(""), httpx.PoolTimeout("")])
async def test_timeout_before_the_request_left_does_not_claim_a_send(client, monkeypatch, error):
    monkeypatch.setattr(client._http, "post", AsyncMock(side_effect=error))

    with pytest.raises(SignalError) as exc:
        await client._rpc("send", {"recipient": ["+15555555555"]})

    assert "timed out" in str(exc.value)
    assert "may have been sent" not in str(exc.value)


@pytest.mark.asyncio
async def test_send_message_timeout_surfaces_the_warning(client, monkeypatch):
    monkeypatch.setattr(client._http, "post", AsyncMock(side_effect=httpx.ReadTimeout("")))

    with pytest.raises(SignalError, match="may have been sent"):
        await client.send_message("+15555555555", "hi")


@pytest.mark.asyncio
async def test_plain_send_keeps_the_default_timeout(client, monkeypatch):
    post = AsyncMock(return_value=_ok_response())
    monkeypatch.setattr(client._http, "post", post)

    await client.send_message("+15555555555", "hi")

    assert post.await_args.kwargs["timeout"] == 10.0


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [
    lambda c, p: c.send_attachment("+15555555555", p),
    lambda c, p: c.send_group_attachment("grp1", p),
    lambda c, p: c.send_note_to_self("n", attachments=[p]),
    lambda c, p: c.send_story(p),
    lambda c, p: c.send_message("+15555555555", "see https://x.test",
                                preview_url="https://x.test", preview_image=p),
])
async def test_sends_that_upload_a_file_get_a_long_timeout(client, monkeypatch, tmp_path, send):
    path = tmp_path / "a.bin"
    path.write_bytes(b"x")
    post = AsyncMock(return_value=_ok_response())
    monkeypatch.setattr(client._http, "post", post)

    await send(client, str(path))

    assert post.await_args.kwargs["timeout"] == 300.0

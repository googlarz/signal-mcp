"""Incoming messages are only POSTed to this computer, or to a host the owner named."""
import socket
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

import pytest

import signal_mcp.server as server
import signal_mcp.webhook as webhook
from signal_mcp.config import get_webhook_url
from signal_mcp.models import Message
from signal_mcp.webhook import check_webhook_url, post_webhook, post_webhook_batch


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("SIGNAL_MCP_WEBHOOK", "SIGNAL_MCP_WEBHOOK_HOSTS", "HTTP_PROXY", "http_proxy",
                 "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(webhook, "_refused", set())


def message() -> Message:
    return Message(id="1", sender="+19999999999", body="secret words", timestamp=datetime(2026, 1, 1))


@pytest.mark.parametrize("url", [
    "http://localhost/hook", "http://LOCALHOST:8080/hook?key=v", "https://localhost/x",
    "http://127.0.0.1:9/", "http://127.0.0.2/", "http://[::1]:8080/hook", "HTTP://localhost/",
])
def test_addresses_on_this_computer_are_accepted(url):
    assert check_webhook_url(url) is True


@pytest.mark.parametrize("url", [
    # other spellings of 127.0.0.1 that only some parsers understand
    "http://127.1/", "http://127.0.1/", "http://2130706433/", "http://0x7f000001/", "http://0x7f.0.0.1/",
    "http://017700000001/", "http://0177.0.0.1/", "http://[::ffff:127.0.0.1]/", "http://[::ffff:7f00:1]/",
    "http://[::127.0.0.1]/", "http://[::1%25lo0]/", "http://%6cocalhost/", "http://localhost%00.evil.test/",
    "http://localhost./", "http://ⓛocalhost/",
    # not loopback
    "http://0.0.0.0/", "http://[::]/", "http://10.0.0.1/", "http://192.168.1.5/", "http://169.254.169.254/",
    "http://[fe80::1]/", "http://evil.test/hook", "http://localhost.evil.test/", "http://127.0.0.1.evil.test/",
    "http://evil.test/?u=http://localhost/", "http://evil.test#@localhost/",
    # userinfo and the characters parsers disagree on
    "http://localhost@evil.test/", "http://127.0.0.1:80@evil.test/", "http://evil.test@localhost/",
    "http://user:pass@127.0.0.1/", "http://@localhost/", "http://evil.test\\@localhost/",
    "http://localhost\\@evil.test/", "http://localhost\\.evil.test/", " http://localhost/",
    "http://localhost\n.evil.test/", "http://local\thost/", "http://localhost/ x",
    # not an http address
    "ftp://localhost/", "file:///etc/passwd", "gopher://127.0.0.1/", "", "localhost:8080/hook",
    "//localhost/hook", "http:/localhost/", "http://", "http://[::1/",
])
def test_everything_else_is_refused(url):
    with pytest.raises(ValueError):
        check_webhook_url(url)


@pytest.mark.parametrize("url", [None, 5, ["http://localhost/"], b"http://localhost/"])
def test_a_url_that_is_not_text_is_refused(url):
    with pytest.raises(ValueError):
        check_webhook_url(url)


def _resolves(*addresses):
    return lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in addresses]


@pytest.mark.parametrize("addresses", [("10.0.0.7",), ("127.0.0.1", "10.0.0.7"), ()])
def test_localhost_must_resolve_to_loopback_only(monkeypatch, addresses):
    monkeypatch.setattr(webhook.socket, "getaddrinfo", _resolves(*addresses))
    with pytest.raises(ValueError):
        check_webhook_url("http://localhost/")


def test_localhost_that_does_not_resolve_is_refused(monkeypatch):
    def fail(*a, **k):
        raise socket.gaierror("no")
    monkeypatch.setattr(webhook.socket, "getaddrinfo", fail)
    with pytest.raises(ValueError):
        check_webhook_url("http://localhost/")


def test_listed_hosts_are_accepted_exactly(monkeypatch):
    monkeypatch.setenv("SIGNAL_MCP_WEBHOOK_HOSTS", " Hooks.Example.test , [2001:db8::1],10.0.0.7,münchen.test,")
    for url in ("https://hooks.example.test/x", "http://HOOKS.EXAMPLE.TEST:8443/", "http://[2001:db8::1]/",
                "http://10.0.0.7:5000/", "http://münchen.test/", "http://xn--mnchen-3ya.test/"):
        assert check_webhook_url(url) is False, url
    for url in ("https://sub.hooks.example.test/", "https://hooks.example.test.evil.test/",
                "https://example.test/", "https://hooks.example.test./", "http://10.0.0.70/",
                "https://hooks.example.test@evil.test/", "https://user@hooks.example.test/",
                "ftp://hooks.example.test/"):
        with pytest.raises(ValueError):
            check_webhook_url(url)


def test_a_wildcard_is_not_a_listed_host(monkeypatch):
    monkeypatch.setenv("SIGNAL_MCP_WEBHOOK_HOSTS", "*,*.evil.test,evil.test:80")
    for url in ("http://evil.test/", "http://a.evil.test/"):
        with pytest.raises(ValueError):
            check_webhook_url(url)


def test_the_owners_own_url_skips_the_host_check(monkeypatch):
    url = "https://user:token@hooks.example.test/x"
    with pytest.raises(ValueError):
        check_webhook_url(url)
    assert check_webhook_url(url, trusted=True) is False
    monkeypatch.setenv("SIGNAL_MCP_WEBHOOK", url)
    assert check_webhook_url(url) is False
    for other in (url + "/more", url.replace("example", "evil"), "https://hooks.example.test/x"):
        with pytest.raises(ValueError):
            check_webhook_url(other)


def test_the_owners_url_still_has_to_be_http():
    with pytest.raises(ValueError):
        check_webhook_url("file:///etc/passwd", trusted=True)


class _Recorder(ThreadingHTTPServer):
    """A real local server that records what reaches it and answers with a fixed status."""

    def __init__(self, status=200, location=None):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, self.rfile.read(int(self.headers.get("Content-Length", 0)))))
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server_address[1]}/hook"


@pytest.fixture
def recorder():
    made = []

    def make(*args, **kwargs):
        made.append(_Recorder(*args, **kwargs))
        return made[-1]

    yield make
    for item in made:
        item.shutdown()
        item.server_close()


@pytest.fixture
def no_wait():
    with patch("signal_mcp.webhook.asyncio.sleep", new=AsyncMock()):
        yield


async def test_a_local_receiver_gets_the_message(recorder):
    target = recorder()
    assert await post_webhook(target.url, message()) is True
    assert b"secret words" in target.seen[0][1]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("trusted", [False, True])
async def test_a_redirect_is_a_failure_and_is_not_followed(recorder, no_wait, status, trusted):
    elsewhere = recorder()
    target = recorder(status, location=elsewhere.url)
    assert await post_webhook(target.url, message(), trusted=trusted) is False
    assert target.seen and not elsewhere.seen


async def test_a_proxy_from_the_environment_never_sees_a_local_post(recorder, monkeypatch):
    proxy, target = recorder(), recorder()
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, proxy.url)
    assert await post_webhook(target.url, message()) is True
    assert target.seen and not proxy.seen


async def test_a_refused_url_gets_no_request_and_is_logged_once(caplog):
    url = "http://evil.test/hook?token=topsecret"
    with patch("signal_mcp.webhook.httpx.AsyncClient", side_effect=AssertionError("must not connect")):
        with caplog.at_level("WARNING"):
            assert await post_webhook(url, message()) is False
            assert await post_webhook_batch(url, [message(), message()]) == 0
    assert len(caplog.records) == 1
    assert "SIGNAL_MCP_WEBHOOK_HOSTS" in caplog.text and "evil.test" in caplog.text
    assert "topsecret" not in caplog.text and "secret words" not in caplog.text


async def test_each_refused_url_is_logged_and_the_memory_is_bounded(caplog):
    with caplog.at_level("WARNING"):
        for i in range(150):
            await post_webhook(f"http://h{i}.test/", message())
    assert len(caplog.records) == 150
    assert len(webhook._refused) <= 100


async def test_the_batch_passes_on_that_the_url_is_the_owners(recorder):
    seen = []

    async def fake(url, msg, *, trusted=False):
        seen.append(trusted)
        return True

    with patch("signal_mcp.webhook.post_webhook", new=fake):
        await post_webhook_batch("http://x.test/", [message()], trusted=True)
        await post_webhook_batch("http://x.test/", [message()])
    assert seen == [True, False]


@pytest.fixture
def tool(monkeypatch):
    """set_webhook with the account-control tools on and the human saying yes."""
    from tests.test_server_admin import _call, _ctx
    monkeypatch.setattr(server, "_ADMIN_TOOLS_ENABLED", True)
    monkeypatch.setattr(server, "_NO_ADMIN_TOOLS", False)
    ctx = _ctx()

    async def call(arguments):
        return await _call(ctx, "set_webhook", arguments)

    call.asked = ctx.session.elicit_form
    return call


@pytest.mark.parametrize("url", ["http://evil.test/hook", "http://localhost@evil.test/", "http://127.1/"])
async def test_the_tool_refuses_before_asking_and_saves_nothing(tool, url):
    out = await tool({"url": url})
    assert out.is_error and "webhook" in out.content[0].text.lower()
    tool.asked.assert_not_awaited()
    assert get_webhook_url() is None


async def test_the_tool_saves_a_local_url_and_clears_it(tool):
    out = await tool({"url": "http://localhost:9/hook"})
    assert not out.is_error and "SIGNAL_MCP_WEBHOOK_HOSTS" not in out.content[0].text
    assert get_webhook_url() == "http://localhost:9/hook"
    assert not (await tool({"url": ""})).is_error
    assert get_webhook_url() is None


async def test_the_tool_says_the_watcher_needs_the_listed_host_too(monkeypatch, tool):
    monkeypatch.setenv("SIGNAL_MCP_WEBHOOK_HOSTS", "hooks.example.test")
    out = await tool({"url": "https://hooks.example.test/x"})
    assert not out.is_error and "SIGNAL_MCP_WEBHOOK_HOSTS" in out.content[0].text
    assert "hooks.example.test" in tool.asked.call_args.args[0]


async def test_the_tool_checks_again_when_it_saves(monkeypatch, tool):
    """The list can change between the question and the save."""
    monkeypatch.setenv("SIGNAL_MCP_WEBHOOK_HOSTS", "hooks.example.test")

    async def approve(*args):
        monkeypatch.delenv("SIGNAL_MCP_WEBHOOK_HOSTS")
        from types import SimpleNamespace
        return SimpleNamespace(action="accept", content={"approve": True})

    tool.asked.side_effect = approve
    out = await tool({"url": "https://hooks.example.test/x"})
    assert out.is_error
    assert get_webhook_url() is None


@pytest.mark.parametrize("url", [["http://localhost/"], {"u": 1}, 5])
async def test_a_hand_edited_config_value_never_raises(caplog, url):
    with caplog.at_level("WARNING"):
        assert await post_webhook(url, message()) is False
        assert await post_webhook_batch(url, [message()]) == 0
    assert len(caplog.records) == 1


def test_the_tool_description_states_the_restriction():
    description = next(t for t in server.TOOLS if t.name == "set_webhook").description
    assert "loopback" in description and "SIGNAL_MCP_WEBHOOK_HOSTS" in description

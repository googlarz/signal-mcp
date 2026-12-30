"""Async webhook dispatcher — POST incoming messages to a local HTTP endpoint.

Every incoming message goes to this URL, so where it may point is restricted: this computer, a host
listed in SIGNAL_MCP_WEBHOOK_HOSTS, or the URL the owner set in SIGNAL_MCP_WEBHOOK (or passed as
trusted). Redirects are never followed, whoever set the URL.
"""

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from .models import Message

logger = logging.getLogger(__name__)

_WEBHOOK_TIMEOUT = 10.0   # seconds
_WEBHOOK_RETRIES = 2
_WEBHOOK_MAX_CONCURRENCY = 10  # cap simultaneous outbound POSTs during a catch-up batch
_ENV_URL = "SIGNAL_MCP_WEBHOOK"
_ENV_HOSTS = "SIGNAL_MCP_WEBHOOK_HOSTS"
_MAX_REMEMBERED = 100
_refused: set[str] = set()  # URLs whose refusal has been logged


def _listed_hosts() -> set[str]:
    """SIGNAL_MCP_WEBHOOK_HOSTS: host names or addresses, separated by commas or spaces."""
    entries = re.split(r"[\s,]+", os.environ.get(_ENV_HOSTS, ""))
    return {entry.lower().removeprefix("[").removesuffix("]") for entry in entries if entry}


def _loopback_address(text: str) -> bool:
    if "%" in text:  # a zone id or an escape: not something to guess about
        return False
    try:
        address = ipaddress.ip_address(text)
    except ValueError:  # includes short, decimal and hex spellings such as 127.1
        return False
    # ::ffff:127.0.0.1 counts as loopback only on some Python versions
    return address.is_loopback and getattr(address, "ipv4_mapped", None) is None


def _is_loopback(host: str) -> bool:
    if host != "localhost":
        return _loopback_address(host)
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return bool(found) and all(_loopback_address(entry[4][0]) for entry in found)


def check_webhook_url(url: str, *, trusted: bool = False) -> bool:
    """Raise ValueError unless incoming messages may be POSTed to *url*; True if it is on this computer.

    The host is read by httpx, which is also what connects, so it cannot be understood two ways.
    *trusted*, or a URL equal to SIGNAL_MCP_WEBHOOK, skips the host check: the owner chose it."""
    if not isinstance(url, str):
        raise ValueError("The webhook URL must be text.")
    trusted = trusted or url == os.environ.get(_ENV_URL)
    if not trusted and any(char <= " " or char in "\\\x7f" for char in url):
        raise ValueError("The webhook URL must not contain spaces, control characters or backslashes.")
    try:
        parsed = httpx.URL(url)
        host = parsed.raw_host.decode("ascii").lower()
        names = {host, parsed.host.lower()}  # an international name in either form
    except Exception as e:
        raise ValueError(f"The webhook URL cannot be read ({type(e).__name__}).") from None
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError("The webhook URL must be an http:// or https:// address with a host.")
    local = _is_loopback(host)
    if trusted:
        return local
    # "localhost@example.com" goes to example.com
    if parsed.userinfo or "@" in urlsplit(url).netloc:
        raise ValueError("The webhook URL must not have a user name or password (nothing with '@' "
                         "before the host).")
    if not local and not names & _listed_hosts():
        raise ValueError(
            f"Webhook host {host[:100]!r} is not this computer. Messages are only posted to localhost or a "
            f"loopback address (127.0.0.1, ::1); to allow another host, add it to {_ENV_HOSTS} in the "
            "environment of the process that posts (usually the watch service)."
        )
    return local


def _log_refusal(url: str, reason: Exception) -> None:
    """Once per URL. The URL itself is left out: it may carry a token."""
    if url in _refused:
        return
    if len(_refused) >= _MAX_REMEMBERED:
        _refused.clear()
    _refused.add(url)
    logger.warning("Webhook not sent: %s", reason)


def _message_to_payload(msg: Message) -> dict:
    """Serialise a Message to a webhook payload dict."""
    return {
        "event": "message",
        "timestamp": msg.timestamp.isoformat(),
        "sender": msg.sender,
        "recipient": msg.recipient,
        "group_id": msg.group_id,
        "body": msg.body,
        "quote_id": msg.quote_id,
        "attachments": [
            {
                "content_type": a.content_type,
                "filename": a.filename,
                "local_path": a.local_path,
                "size": a.size,
            }
            for a in msg.attachments
        ],
        "is_read": msg.is_read,
        "receipt_type": msg.receipt_type,
        "expires_in_seconds": msg.expires_in_seconds,
        "view_once": msg.view_once,
    }


async def post_webhook(url: str, msg: Message, *, trusted: bool = False) -> bool:
    """POST *msg* as JSON to *url*. Returns True on success.

    The URL is checked before every POST (see check_webhook_url); a redirect is a failure.
    Retries up to _WEBHOOK_RETRIES times with exponential back-off.
    Never raises — logs errors instead so the watch loop keeps running.
    """
    try:
        local = await asyncio.to_thread(check_webhook_url, url, trusted=trusted)
    except Exception as e:  # anything unexpected refuses too
        _log_refusal(str(url), e)  # str: webhook.json may hold anything
        return False
    payload = _message_to_payload(msg)
    last_err: Exception | None = None
    # a transport of our own leaves HTTP_PROXY and ALL_PROXY unused: a proxy would take a local
    # POST off this computer
    options = {"transport": httpx.AsyncHTTPTransport()} if local else {}
    async with httpx.AsyncClient(timeout=_WEBHOOK_TIMEOUT, follow_redirects=False, **options) as client:
        for attempt in range(_WEBHOOK_RETRIES + 1):
            try:
                resp = await client.post(
                    url,
                    content=json.dumps(payload, default=str),
                    headers={"Content-Type": "application/json"},
                )
                resp.raise_for_status()
                return True
            except Exception as e:
                last_err = e
                if attempt < _WEBHOOK_RETRIES:
                    await asyncio.sleep(0.5 * (2 ** attempt))
    logger.warning("Webhook POST to %s failed: %s", url, last_err)
    return False


async def post_webhook_batch(url: str, messages: list[Message], *, trusted: bool = False) -> int:
    """Post multiple messages to the webhook URL concurrently. Returns success count.

    Concurrency is capped so a large catch-up batch (e.g. after being offline)
    doesn't open hundreds of simultaneous outbound connections at once.
    """
    if not messages:
        return 0
    sem = asyncio.Semaphore(_WEBHOOK_MAX_CONCURRENCY)

    async def _bounded(m: Message) -> bool:
        async with sem:
            return await post_webhook(url, m, trusted=trusted)

    results = await asyncio.gather(*[_bounded(m) for m in messages])
    return sum(results)

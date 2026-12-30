"""Async signal-cli JSON-RPC client. Single backend for all reads and writes."""

import asyncio
import base64
import contextlib
import contextvars
import functools
import io
import itertools
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx

from .config import (
    ATTACHMENT_DIR,
    DAEMON_MESSAGES_LOG,
    DAEMON_PORT,
    DAEMON_URL,
    SIGNAL_CLI_ATTACHMENTS_DIR,
    check_sticker_pack,
    clear_daemon_pid,
    detect_account,
    ensure_attachment_dir,
    is_service_installed,
    read_daemon_pid,
    save_daemon_pid,
    signal_cli_not_found_message,
    validate_send_path,
)
from . import config as _config
from .formatting import parse_styled_text, parse_styled_text_mapped
from .models import Attachment, Contact, Group, GroupMember, Message, SendResult
from . import store as _store


logger = logging.getLogger(__name__)


class SignalError(Exception):
    pass


class SignalCliNotFoundError(SignalError):
    """The signal-cli executable isn't on PATH; retrying won't help."""


class RecipientFailureError(SignalError):
    """signal-cli reported a failure for every recipient."""

    def __init__(self, message: str, result):
        super().__init__(message)
        self.result = result


class PartialDeliveryError(SignalError):
    """signal-cli delivered to some recipients and failed for others: what went out stays out."""

    def __init__(self, message: str, result):
        super().__init__(message)
        self.result = result


class DaemonUnreachableError(SignalError):
    """No connection to the signal-cli daemon could be made."""


class DaemonAutoReceiveError(SignalError):
    """The daemon receives on its own (--receive-mode on-start), so it can't be polled."""


class ReceiveBusyError(SignalError):
    """Another process holds the account lock."""


_rpc_id = itertools.count(1)

# E.164 phone number validation
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")


def _validate_e164(number: str) -> None:
    """Raise SignalError if number is not valid E.164 format."""
    # fullmatch: "$" would let a trailing newline through
    if not (isinstance(number, str) and _E164_RE.fullmatch(number)):
        raise SignalError(
            f"Invalid phone number '{number}' — must be E.164 format (e.g. +12125551234)"
        )


# Signal usernames are "nickname.discriminator" (3-32 char nickname, 2+ digit
# discriminator); signal-cli also accepts a username link.
_USERNAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{2,31}\.\d{2,9}$")
_USERNAME_LINK_PREFIX = "https://signal.me/#eu/"


def _direct_target(recipient: str | None, username: str | None) -> dict:
    """Validated `send` params addressing one contact by number or by username."""
    if bool(recipient) == bool(username):
        raise SignalError("Provide exactly one of recipient or username")
    if username:
        if not (_USERNAME_RE.fullmatch(username) or username.startswith(_USERNAME_LINK_PREFIX)):
            raise SignalError(
                f"Invalid username '{username}' — expected nickname.digits (e.g. alice.42) "
                f"or a {_USERNAME_LINK_PREFIX}… link"
            )
        return {"username": [username]}
    _validate_e164(recipient)
    return {"recipient": [recipient]}


def _checked_send_path(path: str) -> str:
    """Resolve a local file the AI wants to send, enforcing the SEND_ROOTS allowlist."""
    try:
        return str(validate_send_path(path))
    except ValueError as e:
        raise SignalError(str(e)) from e


def _attachment_files(path: str | list[str]) -> list[tuple[str, int]]:
    """(checked path, size in bytes) of every file to send, in order and without repeats.

    A missing file is an error before anything is sent: signal-cli would otherwise drop it silently."""
    files: dict[str, int] = {}
    for item in [path] if isinstance(path, str) else path:
        if not (isinstance(item, str) and item.strip()):
            raise SignalError(f"Not a file path, nothing was sent: {item!r}")
        checked = _checked_send_path(item)
        try:
            size = os.stat(checked).st_size
        except OSError:
            raise SignalError(f"File not found, nothing was sent: {item}") from None
        if not os.path.isfile(checked):
            raise SignalError(f"Not a file, nothing was sent: {item}")
        files[checked] = size
    if not files:
        raise SignalError("No file to send.")
    return list(files.items())


def _file_report(files: list[tuple[str, int]]) -> list[dict]:
    return [{"name": os.path.basename(name), "bytes": size} for name, size in files]


def _one_conversation(recipient: str | None, group_id: str | None) -> None:
    """Exactly one of recipient and group_id: with both, the request would quietly go to the group only."""
    if recipient and group_id:
        raise SignalError("Give either recipient or group_id, not both; nothing was sent or changed.")
    if not recipient and not group_id:
        raise SignalError("Either recipient or group_id must be provided")


def _text_list(name: str, value) -> list[str]:
    """A list of non-empty texts (empty list allowed); anything else is an error, never silently reshaped."""
    if value is None:
        return []
    if not (isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)):
        raise SignalError(f"{name} must be a list of non-empty texts")
    return value


def _no_overlap(add_name: str, add: list[str], remove_name: str, remove: list[str]) -> None:
    both = sorted(set(add) & set(remove))
    if both:
        raise SignalError(f"{', '.join(both)} is in both {add_name} and {remove_name}; nothing was changed.")


def _mention_strings(mentions: list[dict]) -> list[str]:
    # signal-cli's mention parser only accepts "start:length:author" strings
    # (it calls Pattern.matcher() on each element) — a JSON object throws
    # ClassCastException on signal-cli's side.
    return [f"{m['start']}:{m['length']}:{m['author']}" for m in mentions]


def _quote_attachment(spec: str) -> str:
    """Validate the optional previewFile in a 'contentType[:filename[:previewFile]]' spec."""
    parts = spec.split(":", 2)
    if len(parts) == 3:
        parts[2] = _checked_send_path(parts[2])
    return ":".join(parts)


def check_send_options(
    file_count: int,
    quote_author=None, quote_timestamp=None, quote_message=None, quote_mentions=None,
    quote_text_styles=None, quote_attachments=None, preview_url=None, preview_title=None,
    preview_description=None, preview_image=None, story_author=None, story_timestamp=None,
    attachment_dimensions=None, attachment_blurhash=None, **_other,
) -> None:
    """Refuse send options that would be dropped or do not fit the files. Nothing is sent or asked first."""
    quoting = {"quote_author": quote_author, "quote_timestamp": quote_timestamp,
               "quote_message": quote_message, "quote_mentions": quote_mentions,
               "quote_text_styles": quote_text_styles, "quote_attachments": quote_attachments}
    given = [name for name, value in quoting.items() if value]
    if given and not (quote_author and quote_timestamp):
        missing = [name for name in ("quote_author", "quote_timestamp") if not quoting[name]]
        raise SignalError(f"{' and '.join(missing)} required with {', '.join(given)}, "
                          "otherwise the quote would be dropped")
    if (preview_title or preview_description or preview_image) and not preview_url:
        raise SignalError("preview_url is required with preview_title, preview_description and preview_image")
    if bool(story_author) != bool(story_timestamp):
        raise SignalError("story_author and story_timestamp are required together")
    for name, values in (("attachment_dimensions", attachment_dimensions),
                         ("attachment_blurhash", attachment_blurhash)):
        if values and len(values) != file_count:
            raise SignalError(f"{name} has {len(values)} entries but {file_count} file(s) "
                              "are sent; give one per file (use '' to skip one)")
    check_mentions(quote_mentions, "quote_mentions")
    if quote_author and quote_timestamp:
        for spec in quote_attachments or []:
            _quote_attachment(spec)
    if preview_url and preview_image:
        _checked_send_path(preview_image)


def check_mentions(mentions, name: str = "mentions") -> None:
    """Each mention needs integer start and length and an author, or signal-cli's string cannot be built."""
    if mentions is None:
        return
    if not isinstance(mentions, list):
        raise SignalError(f"{name} must be a list of {{start, length, author}}")
    for number, mention in enumerate(mentions, 1):
        if not isinstance(mention, dict):
            raise SignalError(f"{name} #{number} must be {{start, length, author}}, not {mention!r}")
        for key in ("start", "length"):
            value = mention.get(key)
            if not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
                raise SignalError(f"{name} #{number}: {key} is missing or not a whole number")
        if not (isinstance(mention.get("author"), str) and mention["author"]):
            raise SignalError(f"{name} #{number}: author is missing")


def check_end_session(message, options: dict) -> None:
    if message or any(options.values()):
        raise SignalError("end_session only resets the session and sends no message: "
                          "pass message '' and no other options, or send without end_session")


def check_poll(question, options) -> None:
    if not (isinstance(question, str) and question.strip()):
        raise SignalError("question must not be empty")
    if not (isinstance(options, list) and all(isinstance(o, str) and o.strip() for o in options)):
        raise SignalError("options must be a list of non-empty texts")
    if len(options) < 2:
        raise SignalError("Poll requires at least 2 options")
    if len(set(options)) != len(options):
        raise SignalError("Poll options must all be different")


def check_edit_text(message) -> None:
    if not (isinstance(message, str) and message.strip()):
        raise SignalError("message must not be empty")


def check_members(members) -> None:
    if not isinstance(members, list):
        raise SignalError("members must be a list of non-empty texts")
    _text_list("members", members)  # an empty list is a group of just you


def profile_params(
    name: str | None = None,
    about: str | None = None,
    avatar_path: str | None = None,
    remove_avatar: bool = False,
    given_name: str | None = None,
    family_name: str | None = None,
    about_emoji: str | None = None,
    mobilecoin_address: str | None = None,
) -> dict:
    params: dict = {}
    # --name is only a CLI alias of --given-name; over JSON-RPC signal-cli
    # reads "given-name"/"givenName" and silently ignores "name".
    if given_name is None:
        given_name = name
    if given_name is not None:
        if not given_name.strip():
            raise SignalError("Profile name cannot be empty; leave it out to keep the current one. Nothing was changed.")
        params["givenName"] = given_name
    if family_name is not None:
        params["familyName"] = family_name
    if about is not None:
        params["about"] = about
    if about_emoji is not None:
        params["aboutEmoji"] = about_emoji
    if mobilecoin_address is not None:
        params["mobileCoinAddress"] = mobilecoin_address
    if avatar_path is not None:
        try:
            params["avatar"] = str(validate_send_path(avatar_path))
        except ValueError as e:
            raise SignalError(str(e)) from e
    if remove_avatar:
        params["removeAvatar"] = True
    if not params:
        raise SignalError("Nothing to change: give at least one profile field or remove_avatar")
    return params


def group_update_params(
    group_id: str,
    name: str | None = None,
    description: str | None = None,
    add_members: list[str] | None = None,
    remove_members: list[str] | None = None,
    expiration_seconds: int | None = None,
    add_admins: list[str] | None = None,
    remove_admins: list[str] | None = None,
    link_mode: str | None = None,
    avatar_path: str | None = None,
    ban_members: list[str] | None = None,
    unban_members: list[str] | None = None,
    reset_link: bool = False,
    permission_add_member: str | None = None,
    permission_edit_details: str | None = None,
    permission_send_messages: str | None = None,
    member_label: str | None = None,
    member_label_emoji: str | None = None,
) -> dict:
    """Update group properties (name, description, members, admins, expiry timer, invite link).

    member_label/member_label_emoji set the CALLING account's own label in the group only.
    """
    add_members, remove_members = _text_list("add_members", add_members), _text_list("remove_members", remove_members)
    add_admins, remove_admins = _text_list("add_admins", add_admins), _text_list("remove_admins", remove_admins)
    ban_members, unban_members = _text_list("ban_members", ban_members), _text_list("unban_members", unban_members)
    _no_overlap("add_members", add_members, "remove_members", remove_members)
    _no_overlap("add_admins", add_admins, "remove_admins", remove_admins)
    _no_overlap("ban_members", ban_members, "unban_members", unban_members)
    params: dict = {"groupId": group_id}
    if name is not None:
        params["name"] = name
    if description is not None:
        params["description"] = description
    if add_members:
        params["member"] = add_members
    if remove_members:
        params["removeMember"] = remove_members
    if expiration_seconds is not None:
        params["expiration"] = expiration_seconds
    if add_admins:
        params["admin"] = add_admins
    if remove_admins:
        params["removeAdmin"] = remove_admins
    if link_mode == "reset":
        # signal-cli's --link has no "reset" choice; resetting is the separate --reset-link flag
        reset_link = True
    elif link_mode is not None:
        # Values: "disabled", "enabled", "enabled-with-approval"
        params["link"] = link_mode
    if reset_link:
        params["resetLink"] = True
    if avatar_path is not None:
        params["avatar"] = _checked_send_path(avatar_path)
    if ban_members:
        params["ban"] = ban_members
    if unban_members:
        params["unban"] = unban_members
    # Values: "every-member", "only-admins"
    if permission_add_member is not None:
        params["setPermissionAddMember"] = permission_add_member
    if permission_edit_details is not None:
        params["setPermissionEditDetails"] = permission_edit_details
    if permission_send_messages is not None:
        params["setPermissionSendMessages"] = permission_send_messages
    if member_label is not None:
        params["memberLabel"] = member_label
    if member_label_emoji is not None:
        params["memberLabelEmoji"] = member_label_emoji
    if len(params) == 1:
        raise SignalError("Nothing to change: give at least one group setting besides group_id")
    return params


_TRUST_HOW = (
    "Check the safety number with the contact, then trust it: `signal-cli -a ACCOUNT trust NUMBER -v "
    "SAFETY_NUMBER` with the daemon stopped, or the trust_identity tool where the server runs with "
    "SIGNAL_MCP_ADMIN_TOOLS=1."
)
_SIGNAL_ERROR_HINTS: list[tuple[str, str]] = [
    ("untrusted identity", f"The contact's device may have changed. {_TRUST_HOW}"),
    ("unverified identity", f"The contact's device may have changed. {_TRUST_HOW}"),
    ("identity key mismatch", f"Safety number changed. {_TRUST_HOW}"),
    ("rate limit", "Signal rate limit reached — wait a minute before sending more messages."),
    ("not a member", "You are not a member of this group. Use list_groups to verify group IDs."),
    ("invalid number", "Phone number not registered on Signal. Verify with get_profile first."),
    ("group not found", "Group ID not found. Use list_groups to get current group IDs."),
]


def _enhance_error(msg: str) -> str:
    lower = msg.lower()
    for keyword, hint in _SIGNAL_ERROR_HINTS:
        if keyword in lower:
            return f"{msg}\n→ {hint}"
    return msg


def _rpc_entries(obj) -> list[dict]:
    """Every per-recipient entry in any 'results' list nested in obj."""
    entries = []
    if isinstance(obj, dict):
        results = obj.get("results")
        if isinstance(results, list):
            entries.extend(entry for entry in results if isinstance(entry, dict))
        for value in obj.values():
            entries.extend(_rpc_entries(value))
    elif isinstance(obj, list):
        for item in obj:
            entries.extend(_rpc_entries(item))
    return entries


def _find_rpc_failures(obj) -> list[dict]:
    """The non-SUCCESS entries of any 'results' list nested in obj.

    signal-cli can return HTTP 200 with per-recipient failures (e.g.
    UNREGISTERED_FAILURE, IDENTITY_FAILURE) buried in a 'results' array.
    """
    return [entry for entry in _rpc_entries(obj) if entry.get("type") not in (None, "SUCCESS")]


def _recipient_name(entry: dict) -> str:
    address = entry.get("recipientAddress") or {}
    return address.get("number") or address.get("username") or address.get("uuid") or "an unnamed recipient"


def _partial_delivery(method: str, result, failures: list[dict]) -> PartialDeliveryError | None:
    """The error for a send that reached some recipients and failed for others; None if it reached nobody."""
    reached = [e for e in _rpc_entries(result) if e not in failures]
    if not reached:
        return None
    got = ", ".join(_recipient_name(e) for e in reached)
    failed = ", ".join(f"{_recipient_name(e)} ({e.get('type')})" for e in failures)
    # what the caller needs to carry on with what was created: a poll is voted on by its timestamp,
    # a new group is found by its id
    ids = ", ".join(f"{key}={result[key]}" for key in ("groupId", "timestamp")
                    if isinstance(result, dict) and result.get(key) is not None)
    return PartialDeliveryError(
        f"Partly delivered: signal-cli sent '{method}' to {got}, but it failed for {failed}"
        f"{f' ({ids})' if ids else ''}. Do not resend to the recipients who received it.",
        result,
    )


def _sent_timestamp(result) -> tuple[int, bool]:
    """(timestamp, confirmed) of a send. Without a usable timestamp in signal-cli's reply the message
    may still have gone out, so the local clock stands in and the caller says it is not confirmed."""
    ts = result.get("timestamp") if isinstance(result, dict) else None
    if isinstance(ts, int) and not isinstance(ts, bool) and ts > 0:
        return ts, True
    return int(time.time() * 1000), False


# RPC methods that deliver something to other people or devices: when one times out, signal-cli
# may well have sent it already, so a blind retry risks a duplicate.
_DELIVERY_METHODS = frozenset({
    "send", "sendStory", "sendReaction", "sendTyping", "sendReceipt", "remoteDelete",
    "sendAdminDelete", "sendPinMessage", "sendUnpinMessage", "sendPollCreate", "sendPollVote",
    "sendPollTerminate", "sendMessageRequestResponse", "sendContacts", "sendSyncRequest",
    "updateGroup", "joinGroup", "quitGroup", "terminateGroup",
})
_MAY_HAVE_SENT = (" The message may have been sent anyway: check the conversation "
                  "before retrying, or it could be delivered twice.")
_MAY_HAVE_APPLIED = " It may have been applied anyway: check before retrying."
_NEW_CONTENT_METHODS = frozenset({"send", "sendStory", "sendPollCreate"})  # a retry would duplicate a message


def _uncertain(method: str) -> str:
    """What to add to an error after which a delivery method may or may not have taken effect."""
    if method not in _DELIVERY_METHODS:
        return ""
    return _MAY_HAVE_SENT if method in _NEW_CONTENT_METHODS else _MAY_HAVE_APPLIED
_UPLOAD_PARAMS = ("attachment", "previewImage", "quoteAttachment")
_UPLOAD_TIMEOUT = 300.0  # signal-cli answers only after the upload has finished


class _RateLimiter:
    """Token bucket: burst up to `rate` calls then refill at rate/per calls per second."""

    def __init__(self, rate: int = 20, per: float = 60.0):
        self._rate = rate
        self._per = per
        self._tokens = float(rate)
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last
            self._tokens = min(self._rate, self._tokens + elapsed * self._rate / self._per)
            self._last = now
            if self._tokens < 1:
                wait = (1 - self._tokens) * self._per / self._rate
                await asyncio.sleep(wait)
                self._tokens = 0.0
            else:
                self._tokens -= 1.0

# Module-level contact name cache: number → display_name
_contact_cache: dict[str, str] = {}
# The cached names that the owner set (nickname or contact name), not the other party.
_owner_set_names: dict[str, str] = {}
_contact_cache_loaded: bool = False
_contact_cache_at: float = 0.0
_CACHE_TTL: float = 300.0  # refresh every 5 minutes

# Module-level group name cache: group_id → group_name
_group_cache: dict[str, str] = {}
_group_cache_loaded: bool = False
_group_cache_at: float = 0.0


def _compact(d: dict) -> dict:
    """Drop None/empty values so stored extras and tool output carry no noise."""
    return {k: v for k, v in d.items() if v is not None and v is not False and v not in ("", [], {})}


def _mentions(raw: list | None) -> list[dict]:
    return [
        _compact({"number": m.get("number"), "uuid": m.get("uuid"),
                  "start": m.get("start", 0), "length": m.get("length", 0)})
        for m in raw or []
    ]


def _target(d: dict) -> dict:
    """Common shape of pin/unpin/adminDelete payloads (field names from signal-cli JSON)."""
    return {
        "target_author_number": d.get("targetAuthorNumber"),
        "target_author_uuid": d.get("targetAuthorUuid"),
        "target_timestamp": d.get("targetSentTimestamp"),
    }


def _parse_extras(dm: dict) -> dict:
    """Map optional signal-cli JsonDataMessage fields to Message.extras (snake_case keys)."""
    quote = dm.get("quote") or {}
    sticker = dm.get("sticker") or {}
    story = dm.get("storyContext") or {}
    poll = dm.get("pollCreate") or {}
    vote = dm.get("pollVote") or {}
    pin = dm.get("pinMessage") or {}
    call = dm.get("groupCallUpdate")
    extras = {
        "mentions": _mentions(dm.get("mentions")),
        "text_styles": [
            {"style": s.get("style"), "start": s.get("start", 0), "length": s.get("length", 0)}
            for s in dm.get("textStyles") or []
        ],
        "previews": [
            _compact({"url": p.get("url"), "title": p.get("title"),
                      "description": p.get("description")})
            for p in dm.get("previews") or []
        ],
        "quote": _compact({
            "author_number": quote.get("authorNumber"),
            "author_uuid": quote.get("authorUuid"),
            "text": quote.get("text"),
            "mentions": _mentions(quote.get("mentions")),
            "attachments": [
                _compact({"content_type": a.get("contentType"), "filename": a.get("filename")})
                for a in quote.get("attachments") or []
            ],
        }),
        "voice_note": any(a.get("isVoiceNote") for a in dm.get("attachments") or []),
        "sticker": _compact({"pack_id": sticker.get("packId"),
                             "sticker_id": sticker.get("stickerId")}),
        # receipt is an opaque MobileCoin blob; only the human-readable note is useful
        "payment": _compact({"note": (dm.get("payment") or {}).get("note")}),
        "shared_contacts": [_shared_contact(c) for c in dm.get("contacts") or []],
        "poll_create": _compact({"question": poll.get("question"),
                                 "options": poll.get("options"),
                                 "allow_multiple": poll.get("allowMultiple")}),
        "poll_vote": _compact({"poll_author_number": vote.get("authorNumber"),
                               "poll_author_uuid": vote.get("authorUuid"),
                               "poll_timestamp": vote.get("targetSentTimestamp"),
                               "option_indexes": vote.get("optionIndexes"),
                               "vote_count": vote.get("voteCount")}),
        "poll_terminate": _compact({
            "poll_timestamp": (dm.get("pollTerminate") or {}).get("targetSentTimestamp")}),
        "pin_message": _compact(_target(pin) | {"duration_seconds": pin.get("pinDurationSeconds")}),
        "unpin_message": _compact(_target(dm.get("unpinMessage") or {})),
        "story_context": _compact({"author_number": story.get("authorNumber"),
                                   "author_uuid": story.get("authorUuid"),
                                   "sent_timestamp": story.get("sentTimestamp")}),
        "group_call_update": (_compact({"era_id": call.get("eraId")}) or True) if call else None,
        "is_expiration_update": dm.get("isExpirationUpdate"),
        "is_end_session": dm.get("isEndSession"),
        "is_profile_key_update": dm.get("isProfileKeyUpdate"),
    }
    return _compact(extras)


def _shared_contact(c: dict) -> dict:
    name = c.get("name") or {}
    display = " ".join(filter(None, [name.get("given"), name.get("middle"), name.get("family")]))
    return _compact({
        "name": display or name.get("nickname"),
        "phones": [p.get("value") for p in c.get("phone") or [] if p.get("value")],
        "emails": [e.get("value") for e in c.get("email") or [] if e.get("value")],
        "organization": c.get("organization"),
    })


def _resolve_mentions(body: str, mentions: list[dict], name_of) -> str:
    """Replace each mention placeholder (U+FFFC) with '@name'.

    start/length are UTF-16 code units, so splice on the UTF-16 encoding: an emoji
    before a mention is 2 units but 1 Python codepoint.
    """
    units = body.encode("utf-16-le")
    for m in sorted(mentions, key=lambda m: m.get("start", 0), reverse=True):
        start, end = 2 * m.get("start", 0), 2 * (m.get("start", 0) + m.get("length", 0))
        if end > len(units):
            continue
        name = "@" + name_of(m.get("number") or m.get("uuid") or "")
        units = units[:start] + name.encode("utf-16-le") + units[end:]
    return units.decode("utf-16-le")


_WINDOWS: bool = os.name == "nt"
_DAEMON_START_WINDOW: float = 45.0  # how long one call waits for signal-cli (a cold JVM takes ~15 s)
_DAEMON_POLL: float = 0.5
_DAEMON_RETRY_PACE: float = 10.0  # after a failed start, this process waits this long before the next
_DAEMON_LOST_WINDOW: float = 5.0  # after our signal-cli exits with no other daemon recorded
_DAEMON_ERR_CAP: int = 64 * 1024  # bytes of signal-cli's stderr kept per start
_last_failed_start: float | None = None  # _clock() time of this process's last failed start
_clock = time.monotonic  # one name, so tests can run the start window on a fake clock


def daemon_args(account: str, port: int, receive_mode: str = "manual") -> list[str]:
    """The signal-cli daemon command line, for every place that starts one.

    manual: it receives only when asked (`receive` RPC). With on-start, signal-cli's default, it
    takes messages off the server by itself and nothing here reads them.
    """
    return ["signal-cli", "-u", account, "daemon", "--http", f"localhost:{port}",
            "--no-receive-stdout", "--receive-mode", receive_mode]


def _note(text: str) -> None:
    """Tell the person on stderr; a closed or absent stderr must not stop the work."""
    if sys.stderr is None:  # print(file=None) would write to stdout, the MCP channel
        return
    try:
        print(text, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _keep_errors(pipe) -> None:
    """Copy the first _DAEMON_ERR_CAP bytes of signal-cli's stderr to _config.DAEMON_ERR_FILE.

    Reads on after the cap, so a full pipe never blocks the daemon. The output can name
    numbers and contacts: the file is the owner's only, and no error message repeats it.
    """
    out = None
    try:
        _config.private_dir(_config.DAEMON_ERR_FILE.parent)
        out = os.open(_config.DAEMON_ERR_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    except OSError:
        pass
    try:
        os.chmod(_config.DAEMON_ERR_FILE, 0o600)
    except OSError:
        pass
    left = _DAEMON_ERR_CAP
    try:
        # os.read, not pipe.read: a buffered reader's lock held here would abort interpreter exit.
        while chunk := os.read(pipe.fileno(), 4096):
            if out is not None and left > 0:
                try:
                    os.write(out, chunk[:left])
                    left -= len(chunk)
                except OSError:
                    left = 0  # a full disk ends the keeping, never the draining
    except (OSError, ValueError, TypeError):
        pass  # the pipe closed under us: nothing more to keep
    finally:
        if out is not None:
            os.close(out)


_PROC = Path("/proc")  # Linux: a process's exact arguments, with no ps needed


def _is_signal_cli_args(args: list[str]) -> bool:
    # The native binary, a wrapper script run by its interpreter, or the JVM build's main class.
    named = any(os.path.basename(a) == "signal-cli" for a in args[:2]) or "org.asamk.signal.Main" in args
    return named and "daemon" in args


def _is_signal_cli_daemon(pid: int) -> bool | None:
    """True if *pid* is a running signal-cli daemon, False if it is not (or is gone), None when
    this machine gives no way to tell.

    The PID file outlives a reboot, after which the number may be gone or belong
    to any other program.
    """
    if not _WINDOWS and (_PROC / "self").is_dir():
        try:
            raw = (_PROC / str(pid) / "cmdline").read_bytes()
        except FileNotFoundError:
            return False
        except OSError:
            return None
        return _is_signal_cli_args(raw.decode(errors="replace").split("\0"))
    cmd = (["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"] if _WINDOWS
           else ["ps", "-ww", "-p", str(pid), "-o", "args="])
    try:
        ran = subprocess.run(cmd, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out, err = (x.decode(errors="replace").strip() for x in (ran.stdout, ran.stderr))
    if _WINDOWS:
        # "No tasks are running" is an answer; an error, or nothing at all, is not.
        if ran.returncode != 0 or not (out or err):
            return None
        return out.lower().startswith('"signal-cli.exe"')
    if not out:  # ps exits with 1 and says nothing when there is no such process
        return False if ran.returncode == 1 and not err else None
    return _is_signal_cli_args(out.split())


def _end_daemon(pid: int) -> bool:
    """End *pid* if it is a signal-cli daemon. True if it was one and was told to stop."""
    if _is_signal_cli_daemon(pid) is not True:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:  # gone meanwhile; Windows says so with winerror 87 or 5, not ProcessLookupError
        return False
    return True


_daemon_last_ok_at: float = 0.0   # monotonic timestamp of last confirmed-alive check
_DAEMON_OK_TTL: float = 5.0       # skip HTTP ping if daemon was healthy within this window
async def _kill_process_tree(proc) -> None:
    """Kill *proc* and its children without waiting forever for it to exit.

    On Windows ``signal-cli`` is a .bat that starts java, and ``proc.kill()`` only ends
    the .bat, leaving java (and the pipes) alive, so reap the whole tree there.
    """
    try:
        if os.name == "nt" and proc.pid:
            killer = None
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/F", "/T", "/PID", str(proc.pid),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=5)
            except (OSError, asyncio.TimeoutError) as exc:
                logger.warning("taskkill for signal-cli (pid %s) failed: %r", proc.pid, exc)
                if killer is not None and killer.returncode is None:
                    try:
                        killer.kill()
                    except ProcessLookupError:
                        pass
    finally:
        # Also runs when this coroutine is cancelled during the taskkill wait.
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        logger.warning("signal-cli (pid %s) did not exit after being killed", proc.pid)


_RECEIVE_GRACE: float = 30.0      # seconds `signal-cli receive` may overrun its own --timeout
_FAILED_ENVELOPES_CAP = 5 * 1024 * 1024
_RECEIVE_BATCH = 100              # messages per receive unless the caller says otherwise
_LINE_LIMIT = 16 * 1024 * 1024    # one envelope per line of `signal-cli -o json receive`
_RECEIVE_PING = 15.0              # how often a waiting daemon receive checks that the daemon answers
_RECEIVE_PINGS_LOST = 4           # unanswered checks in a row that mean the daemon hangs
_RECEIVE_CEILING = 3600.0         # most of a daemon receive's bound that its message count can add
_RECEIVE_SLACK = 600.0            # on top of it, e.g. for attachment downloads
_HANDLE_ATTEMPTS = 3              # tries at an envelope while the store is busy (each waits 5 s itself)
_BUSY_PAUSE = 0.5
_IGNORE_FLAGS = ("ignore_attachments", "ignore_stories", "ignore_avatars", "ignore_stickers")
_AUTO_RECEIVE = (
    "The signal-cli daemon receives messages by itself (--receive-mode on-start), so they can't be "
    "fetched and are not stored. Restart it with `signal-mcp daemon`, or add `--receive-mode manual` "
    "to the `signal-cli daemon` command in its service file."
)
_NOT_RUNNING = "signal-cli daemon not running. Run: signal-mcp daemon"
_STILL_PENDING = "The signal-cli daemon is not reachable: not sent, still pending. Run: signal-mcp daemon"
_LOCK_WAIT: float = 35.0          # how long a daemon start or stop waits for the account lock


@contextlib.asynccontextmanager
async def _account_lock(wait: float, until=None):
    """config.account_lock without blocking the event loop. Yields True while holding it.

    until: checked between tries; once true there is nothing left to do and this yields False.
    """
    deadline = _clock() + wait
    while True:
        lock = _config.account_lock(0)
        try:
            lock.__enter__()
            break
        except _config.LockBusy:
            if _clock() >= deadline:
                raise
            await asyncio.sleep(_DAEMON_POLL)
            if until is not None and await until():
                yield False
                return
    try:
        yield True
    finally:
        lock.__exit__(None, None, None)


def _receive_bound(timeout: int, limit: int) -> float:
    """Longest a daemon receive may take: every message arriving just inside the quiet time."""
    return max(timeout, min((limit + 1) * timeout, _RECEIVE_CEILING)) + _RECEIVE_SLACK


async def _finish(coro):
    """Run *coro* to its end even if the caller is cancelled meanwhile, then pass the cancellation on.

    For work on messages signal-cli has already acknowledged: given up half-way, they are lost.
    """
    task = asyncio.ensure_future(coro)
    cancelled = None
    with anyio.CancelScope(shield=True):  # an anyio scope would otherwise cancel again at every await
        while not task.done():
            try:
                await asyncio.wait([task])
            except asyncio.CancelledError as e:
                cancelled = e
    if cancelled:
        if not task.cancelled():
            task.exception()  # seen: the caller gets the cancellation instead
        raise cancelled
    return task.result()


def _about(envelope: dict, account: str) -> tuple[int | None, set[str], bool]:
    """(timestamp, author's names) of the message *envelope* is or, for a delete or an edit,
    changes; the last value says which."""
    data = envelope.get("envelope", envelope)
    sent = (data.get("syncMessage") or {}).get("sentMessage")
    message = sent or data.get("dataMessage") or {}
    edit = data.get("editMessage") or message.get("editMessage") or {}
    remote = message.get("remoteDelete") or {}
    target = edit.get("targetSentTimestamp") or remote.get("targetTimestamp") or remote.get("timestamp")
    authors = [account] if sent else [data.get(k) for k in ("source", "sourceNumber", "sourceUuid")]
    if admin := message.get("adminDelete"):
        target = admin.get("targetSentTimestamp")
        authors = [admin.get("targetAuthorNumber"), admin.get("targetAuthorUuid")]
    return (target or message.get("timestamp") or data.get("timestamp"),
            {name for name in authors if name}, bool(target))


def _waits_for(lines: list[bytes], envelope: dict, account: str) -> bool:
    """Whether *envelope* changes a message that one of the set-aside *lines* is about. It then
    has to be applied again after that line, so it is set aside behind it."""
    target, authors, changes = _about(envelope, account)
    if not changes:
        return False
    for line in lines:
        try:
            timestamp, names, _ = _about(json.loads(line), account)
        except (ValueError, AttributeError):  # cut off: the whole number and an author's name
            number = re.escape(str(target).encode())
            if re.search(rb"(?<!\d)" + number + rb"(?!\d)", line) and any(a.encode() in line for a in authors):
                return True
        else:
            if timestamp == target and authors & names:
                return True
    return False


def _keep_failed_envelope(raw: str, why: Exception | None, account: str = "") -> None:
    """Append an envelope that could not be processed to the owner-only file, up to its cap.

    signal-cli has already taken it off the server, so this is the only copy. Nothing of its
    content goes into the log. why None: an applied envelope, kept only if it is a delete or an
    edit of *account*'s store that has to be applied again after a set-aside message.
    """
    path = _config.FAILED_ENVELOPES_FILE
    line = (raw.rstrip("\n") + "\n").encode()
    what = "could not process an incoming envelope" if why else "could not set a later change aside"
    cause = type(why).__name__ if why else "-"
    try:
        _config.private_dir(path.parent)
        with _store.failed_envelopes_lock():
            if why is None and not (path.exists()
                                    and _waits_for(path.read_bytes().splitlines(), json.loads(raw), account)):
                return
            if (path.stat().st_size if path.exists() else 0) + len(line) > _FAILED_ENVELOPES_CAP:
                logger.error("%s (%s), and %s is full: it is lost", what, cause, path)
                return
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
        if why:
            logger.error("%s (%s); it was kept in %s", what, cause, path)
    except (OSError, _config.LockBusy) as e:
        logger.error("%s (%s) or keep it (%s)", what, cause, e)


# set where a missing daemon is not a reason to start one (see _starts_no_daemon)
_NO_DAEMON_START = contextvars.ContextVar("signal_mcp_no_daemon_start", default=False)


@contextlib.contextmanager
def _no_daemon_start():
    token = _NO_DAEMON_START.set(True)
    try:
        yield
    finally:
        _NO_DAEMON_START.reset(token)


def _starts_no_daemon(method):
    """For work that must not start a daemon as a side effect: calls in it just fail without one."""
    @functools.wraps(method)
    async def wrapper(*args, **kwargs):
        with _no_daemon_start():
            return await method(*args, **kwargs)
    return wrapper


def _busy_message(what: str) -> str:
    return (f"could not {what} the signal-cli daemon: another signal-mcp process has been starting, "
            f"stopping or receiving for {_LOCK_WAIT:g} s. Try again.")


class SignalClient:
    def __init__(self, account: str | None = None, daemon_url: str = DAEMON_URL):
        self._account = account
        self._daemon_url = daemon_url
        self.daemon_receive_mode: str | None = None  # "manual"/"on-start", as the last daemon receive found it
        # Pool size matches the RPC semaphore (4 concurrent RPCs).
        # connect=2.0s is tight since the daemon is localhost; read=None lets
        # per-request timeouts (passed in each _rpc call) govern read duration.
        # 4 more than the RPC semaphore admits, so a health check never waits for a connection
        self._http = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            timeout=httpx.Timeout(connect=2.0, read=None, write=5.0, pool=2.0),
        )
        self._rpc_sem = asyncio.Semaphore(4)   # allow up to 4 concurrent RPCs
        self._daemon_lock = asyncio.Lock()      # single-flight guard for ensure_daemon
        self._background_tasks: list[asyncio.Task] = []
        self._rate_limiter = _RateLimiter(rate=20, per=60.0)  # 20 sends/minute
        self._sent_unmarked: set[int] = set()  # scheduled jobs that went out but could not be marked sent

    @property
    def account(self) -> str:
        if self._account is None:
            self._account = detect_account()
        return self._account

    async def close(self) -> None:
        for task in self._background_tasks:
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self._background_tasks.clear()
        await self._http.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()

    # ── Daemon management ─────────────────────────────────────────────────────

    async def ensure_daemon(self, force: bool = False) -> None:
        """Start signal-cli daemon if not already running (single-flight).

        force: skip the TTL fast path. Callers recovering from a just-observed
        connection failure must pass this — otherwise a daemon that was healthy
        moments ago but has since crashed won't be restarted until the TTL expires.
        """
        # A background watcher owns message ingestion and may deliberately use
        # another source (for example Signal Desktop) or an externally managed
        # signal-cli daemon.  Never start a competing daemon in that case.
        if is_service_installed() or _NO_DAEMON_START.get():
            return
        # TTL fast path: skip HTTP ping if daemon was healthy recently
        if not force and time.monotonic() - _daemon_last_ok_at < _DAEMON_OK_TTL:
            return
        if await self._daemon_alive():
            return

        async with self._daemon_lock:
            # Re-check after acquiring lock: another caller may have started it
            if await self._daemon_alive():
                return

            try:
                async with _account_lock(_LOCK_WAIT, until=self._daemon_alive) as held:
                    if held:
                        await self._start_daemon()
            except _config.LockBusy:
                raise SignalError(_busy_message("start")) from None

    async def _start_daemon(self) -> None:
        """The body of ensure_daemon; the caller holds both locks."""
        global _last_failed_start
        if _last_failed_start is not None:
            # Keeps a watch loop from restarting a signal-cli that keeps failing non-stop.
            await asyncio.sleep(max(0.0, _last_failed_start + _DAEMON_RETRY_PACE - _clock()))
            if await self._daemon_alive():  # another process's daemon came up meanwhile
                _last_failed_start = None
                return
        deadline = _clock() + _DAEMON_START_WINDOW

        # Wait for a daemon another process recorded, re-reading the file after each wait:
        # a newer start may replace it while we wait.
        examined = None
        while (pid := read_daemon_pid()) and pid != examined:
            examined = pid
            if await self._recorded_daemon_came_up(pid, deadline):
                _last_failed_start = None
                return
        # Keep the record when we cannot tell what the pid is: it may still be the daemon.
        if examined and await asyncio.to_thread(_is_signal_cli_daemon, examined) is not None:
            ended = await asyncio.to_thread(_end_daemon, examined)
            if read_daemon_pid() == examined:
                clear_daemon_pid()
            if ended:
                await asyncio.sleep(0.5)

        _note(f"signal-mcp: starting signal-cli, which can take up to {_DAEMON_START_WINDOW:g} s")

        # A window of its own: waiting for another daemon above may have used up the first one.
        deadline = _clock() + _DAEMON_START_WINDOW
        try:
            proc = subprocess.Popen(
                daemon_args(self.account, DAEMON_PORT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError:
            raise SignalCliNotFoundError(signal_cli_not_found_message()) from None
        except OSError as e:
            _last_failed_start = _clock()
            raise SignalError(f"could not start signal-cli daemon: {e}") from e
        other = read_daemon_pid()  # recorded since we looked, by a process starting at the same time
        save_daemon_pid(proc.pid)
        errors = None
        if isinstance(proc.stderr, io.IOBase):
            errors = threading.Thread(target=_keep_errors, args=(proc.stderr,), daemon=True)
            errors.start()

        failed = None
        while True:
            await asyncio.sleep(_DAEMON_POLL)
            if await self._daemon_alive():
                _last_failed_start = None
                return
            if failed is None and proc.poll() is not None:
                if errors is not None:
                    errors.join(timeout=1)
                failed = (f"signal-cli stopped while starting (exit code {proc.returncode}); "
                          f"its output is in {_config.DAEMON_ERR_FILE}")
                if read_daemon_pid() == proc.pid:
                    if other and await asyncio.to_thread(_is_signal_cli_daemon, other) is not False:
                        save_daemon_pid(other)
                    else:
                        clear_daemon_pid()
                # It may have lost to a daemon another process started at the same time, whose pid
                # we may never have seen. So say it now, and raise only if none comes up.
                _note(f"signal-mcp: {failed}. Waiting in case another process is starting it.")
                give_up = min(deadline, _clock() + _DAEMON_LOST_WINDOW)
            if _clock() >= deadline:
                break
            if failed and _clock() >= give_up:
                # the full window is only worth it while another signal-cli is actually there
                for pid in {other, read_daemon_pid()} - {None, proc.pid}:
                    if await asyncio.to_thread(_is_signal_cli_daemon, pid) is not False:
                        break
                else:
                    break

        if failed:
            _last_failed_start = _clock()
            raise SignalError(failed)
        raise SignalError(
            f"signal-cli did not answer within {_DAEMON_START_WINDOW:g} seconds; the next call "
            f"will end it and start another. Its output is in {_config.DAEMON_ERR_FILE}"
        )

    async def _recorded_daemon_came_up(self, pid: int, deadline: float) -> bool:
        """Wait, until `deadline`, for a daemon another process has just started. False once it is
        not (or cannot be told to be) a signal-cli daemon, or is too old to still be starting."""
        try:
            age = max(0.0, time.time() - _config.DAEMON_PID_FILE.stat().st_mtime)
        except OSError:
            return False
        until = min(deadline, _clock() + max(0.0, _DAEMON_START_WINDOW - age))
        while _clock() < until:
            if await asyncio.to_thread(_is_signal_cli_daemon, pid) is not True:
                return False
            await asyncio.sleep(_DAEMON_POLL)
            if await self._daemon_alive():
                return True
        return False

    async def stop_daemon(self) -> bool:
        """Stop the running daemon. Returns True if stopped."""
        try:
            async with _account_lock(_LOCK_WAIT):
                return await self._stop_daemon_locked()
        except _config.LockBusy:
            raise SignalError(_busy_message("stop")) from None

    async def _stop_daemon_locked(self) -> bool:
        pid = read_daemon_pid()
        if pid:
            # Keep the record when we cannot tell what the pid is: it may still be the daemon.
            if await asyncio.to_thread(_is_signal_cli_daemon, pid) is None:
                return False
            ended = await asyncio.to_thread(_end_daemon, pid)
            clear_daemon_pid()
            if ended:
                return True
        try:
            result = subprocess.run(
                ["lsof", "-ti", f"tcp:{DAEMON_PORT}", "-sTCP:LISTEN"],
                capture_output=True, text=True,
            )
            for pid_str in result.stdout.strip().splitlines():
                if pid_str.isdigit() and await asyncio.to_thread(_end_daemon, int(pid_str)):
                    return True
        except FileNotFoundError:
            pass
        return False

    async def _daemon_alive(self) -> bool:
        global _daemon_last_ok_at
        try:
            r = await self._http.post(
                self._daemon_url,
                json={"jsonrpc": "2.0", "method": "version", "id": 0},
                timeout=3.0,
            )
            if r.status_code == 200:
                _daemon_last_ok_at = time.monotonic()
                return True
            return False
        except Exception:
            return False

    async def prewarm(self) -> None:
        """Start daemon in background without blocking. Called at server startup."""
        task = asyncio.create_task(self.ensure_daemon())
        self._background_tasks.append(task)
        task.add_done_callback(lambda t: self._background_tasks.remove(t) if t in self._background_tasks else None)
        # Also start the watchdog (idempotent — starts only once)
        self._start_watchdog()

    def _start_watchdog(self) -> None:
        """Start the daemon watchdog background task exactly once."""
        # Check if a watchdog is already running
        for t in self._background_tasks:
            if not t.done() and getattr(t, "_is_watchdog", False):
                return
        task = asyncio.create_task(self.watchdog())
        task._is_watchdog = True  # type: ignore[attr-defined]
        self._background_tasks.append(task)
        task.add_done_callback(lambda t: self._background_tasks.remove(t) if t in self._background_tasks else None)

    async def watchdog(self) -> None:
        """Periodically check daemon health and restart if dead. Runs forever."""
        while True:
            try:
                await asyncio.sleep(30)
                if not await self._daemon_alive():
                    await self.ensure_daemon()
            except asyncio.CancelledError:
                return
            except Exception:
                pass  # best-effort; never crash the server

    # ── JSON-RPC core ─────────────────────────────────────────────────────────

    async def _rpc(
        self, method: str, params: dict | None = None, timeout: float | None = 10.0, restart: bool = True,
    ) -> dict:
        """One JSON-RPC call. restart: start the daemon and try once more if nothing is listening.
        timeout: None waits for the answer for as long as it takes."""
        payload: dict = {
            "jsonrpc": "2.0",
            "method": method,
            "id": next(_rpc_id),
        }
        if params:
            payload["params"] = params
            if any(key in params for key in _UPLOAD_PARAMS):
                timeout = max(timeout, _UPLOAD_TIMEOUT)

        wait = httpx.Timeout(None, connect=2.0, pool=2.0) if timeout is None else timeout
        for attempt in range(2):
            async with self._rpc_sem:
                try:
                    r = await self._http.post(
                        self._daemon_url, json=payload, timeout=wait
                    )
                    r.raise_for_status()
                    break
                except httpx.ConnectError:
                    if not restart or attempt:
                        raise DaemonUnreachableError(_NOT_RUNNING) from None
                except httpx.TimeoutException as e:
                    # httpx timeout messages are often empty, so spell out what happened.
                    after = f" (timed out after {timeout:g}s)" if timeout else ""
                    msg = f"signal-cli did not answer '{method}' in time{after}."
                    never_left = isinstance(e, (httpx.ConnectTimeout, httpx.PoolTimeout))
                    if method in _DELIVERY_METHODS and not never_left:
                        msg += _MAY_HAVE_SENT
                    error = DaemonUnreachableError if isinstance(e, httpx.ConnectTimeout) else SignalError
                    raise error(msg) from e
                except (httpx.ReadError, httpx.WriteError, httpx.CloseError, httpx.RemoteProtocolError,
                        httpx.DecodingError) as e:
                    # the request may already have reached signal-cli, so never retry it here
                    msg = f"The connection to signal-cli broke during '{method}' ({type(e).__name__})."
                    raise SignalError(msg + _uncertain(method)) from e
                except httpx.HTTPStatusError as e:
                    msg = f"signal-cli error: {_enhance_error(str(e))}"
                    if e.response.status_code >= 500:
                        msg += _uncertain(method)  # it may have failed only after taking effect
                    raise SignalError(msg) from e
            # The daemon may have crashed: restart it before the second attempt. Not while holding a
            # permit: the restart waits for the account lock, whose holder may be waiting for one.
            # force=True: we just observed a live connection failure, so the TTL fast path (which
            # assumes recent health) must not short-circuit this.
            try:
                await self.ensure_daemon(force=True)
            except SignalCliNotFoundError:
                raise
            except SignalError as e:  # nothing was sent: there was nothing to send it to
                raise DaemonUnreachableError(str(e)) from e

        try:
            body = r.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            # HTTP 200 without a JSON-RPC answer: whether it was delivered is unknown
            msg = f"signal-cli answered '{method}' with something that is not a JSON-RPC reply."
            raise SignalError(msg + _uncertain(method))
        if "error" in body:
            error = body["error"]
            raw = error.get("message", str(error)) if isinstance(error, dict) else str(error)
            raise SignalError(f"signal-cli error: {_enhance_error(raw)}")
        result = body.get("result", {})
        failures = _find_rpc_failures(result)
        if failures:
            raise _partial_delivery(method, result, failures) or RecipientFailureError(
                f"signal-cli reported recipient failure(s) for {method}: {failures}", result)
        return result

    # ── Messaging ─────────────────────────────────────────────────────────────

    async def _store_sent(self, message: Message) -> str | None:
        """Save a message that has gone out. The send worked either way, so a store failure is a warning."""
        try:
            await asyncio.to_thread(_store.save_message, message, self.account)
        except Exception as e:
            logger.warning("sent message could not be saved locally: %s", e)
            return f"The message was sent, but it could not be saved in the local store ({e})."
        return None

    async def _send_and_store(
        self, params: dict, dest: str, build, files: list[tuple[str, int]] | None = None,
    ) -> SendResult:
        """`send` RPC, then save build(timestamp) locally. A send that reached only some recipients
        is saved too, then re-raised: it went out, so the stored history must show it."""
        try:
            result = await self._rpc("send", params)
        except PartialDeliveryError as e:
            await self._store_sent(build(_sent_timestamp(e.result)[0]))
            raise
        ts, confirmed = _sent_timestamp(result)
        warning = await self._store_sent(build(ts))
        return SendResult(timestamp=ts, recipient=dest, success=True, files=_file_report(files or []),
                          confirmed=confirmed, warning=warning)

    async def _apply_send_options(
        self,
        params: dict,
        quote_author: str | None = None,
        quote_timestamp: int | None = None,
        quote_message: str | None = None,
        quote_mentions: list[dict] | None = None,
        quote_text_styles: list[str] | None = None,
        quote_attachments: list[str] | None = None,
        preview_url: str | None = None,
        preview_title: str | None = None,
        preview_description: str | None = None,
        preview_image: str | None = None,
        story_author: str | None = None,
        story_timestamp: int | None = None,
        voice_note: bool = False,
        attachment_dimensions: list[str] | None = None,
        attachment_blurhash: list[str] | None = None,
        no_urgent: bool = False,
        notify_self: bool = False,
    ) -> None:
        """Add the optional `send` RPC params shared by all send methods.

        An option whose partner is missing would be dropped without a word, so it is an error instead."""
        check_send_options(
            len(params.get("attachment", [])), quote_author=quote_author, quote_timestamp=quote_timestamp,
            quote_message=quote_message, quote_mentions=quote_mentions, quote_text_styles=quote_text_styles,
            quote_attachments=quote_attachments, preview_url=preview_url, preview_title=preview_title,
            preview_description=preview_description, preview_image=preview_image,
            story_author=story_author, story_timestamp=story_timestamp,
            attachment_dimensions=attachment_dimensions, attachment_blurhash=attachment_blurhash,
        )
        if quote_author and quote_timestamp:
            params["quoteAuthor"] = quote_author
            params["quoteTimestamp"] = quote_timestamp
            if quote_message is None:
                # signal-cli sends "" as the quoted text when quoteMessage is absent,
                # so the quote bubble would be empty wherever the original isn't on hand.
                quote_message = await asyncio.to_thread(
                    _store.get_message_body, quote_timestamp, quote_author
                )
            if quote_message:
                params["quoteMessage"] = quote_message
            if quote_mentions:
                params["quoteMention"] = _mention_strings(quote_mentions)
            if quote_text_styles:
                params["quoteTextStyle"] = quote_text_styles
            if quote_attachments:
                params["quoteAttachment"] = [_quote_attachment(a) for a in quote_attachments]
        if preview_url:
            params["previewUrl"] = preview_url
            if preview_title:
                params["previewTitle"] = preview_title
            if preview_description:
                params["previewDescription"] = preview_description
            if preview_image:
                params["previewImage"] = _checked_send_path(preview_image)
        if story_timestamp:
            params["storyTimestamp"] = story_timestamp
            params["storyAuthor"] = story_author
        if voice_note:
            params["voiceNote"] = True
        if attachment_dimensions:
            params["attachmentDimensions"] = attachment_dimensions
        if attachment_blurhash:
            params["attachmentBlurhash"] = attachment_blurhash
        if no_urgent:
            params["noUrgent"] = True
        if notify_self:
            params["notifySelf"] = True

    async def send_message(
        self,
        recipient: str | None,
        message: str,
        username: str | None = None,
        end_session: bool = False,
        formatting: bool = False,
        **options,
    ) -> SendResult:
        target = _direct_target(recipient, username)
        dest = recipient or username
        await self._rate_limiter.acquire()
        if end_session:
            check_end_session(message, options)
            ts, confirmed = _sent_timestamp(await self._rpc("send", {**target, "endSession": True}))
            return SendResult(timestamp=ts, recipient=dest, success=True, confirmed=confirmed)
        if formatting:
            message, style_ranges = parse_styled_text(message)
        else:
            style_ranges = []
        params: dict = {**target, "message": message}
        if style_ranges:
            params["textStyle"] = style_ranges
        await self._apply_send_options(params, **options)
        quote_timestamp = options.get("quote_timestamp")
        return await self._send_and_store(params, dest, lambda ts: Message(
            id=f"sent_{ts}_{dest}",
            sender=self.account,
            recipient=dest,
            body=message,
            timestamp=datetime.fromtimestamp(ts / 1000),
            quote_id=str(quote_timestamp) if quote_timestamp else None,
        ))

    async def send_group_message(
        self,
        group_id: str,
        message: str,
        mentions: list[dict] | None = None,
        formatting: bool = False,
        **options,
    ) -> SendResult:
        check_mentions(mentions)
        await self._rate_limiter.acquire()
        if formatting:
            # Mention offsets were computed against the text as written (markers
            # included); remap them to the plain text so every range stays inside it
            # (Signal Android drops messages whose style/mention ranges don't fit).
            message, style_ranges, remap = parse_styled_text_mapped(message)
            if mentions:
                mentions = [
                    {**m, "start": remap(m["start"]),
                     "length": remap(m["start"] + m["length"]) - remap(m["start"])}
                    for m in mentions
                ]
        else:
            style_ranges = []
        params: dict = {"groupId": group_id, "message": message}
        if style_ranges:
            params["textStyle"] = style_ranges
        if mentions:
            params["mention"] = _mention_strings(mentions)
        await self._apply_send_options(params, **options)
        quote_timestamp = options.get("quote_timestamp")
        return await self._send_and_store(params, group_id, lambda ts: Message(
            id=f"sent_{ts}_{group_id}",
            sender=self.account,
            body=message,
            timestamp=datetime.fromtimestamp(ts / 1000),
            group_id=group_id,
            quote_id=str(quote_timestamp) if quote_timestamp else None,
            is_read=True,  # sent by us, already "read"
        ))

    async def send_note_to_self(
        self,
        message: str,
        attachments: str | list[str] | None = None,
        **options,
    ) -> SendResult:
        """Send a note to yourself (saved messages).

        message supports lightweight markdown for Signal's native rich text:
        **bold**, ~~strikethrough~~, `monospace`.
        """
        await self._rate_limiter.acquire()
        plain_text, style_ranges = parse_styled_text(message)
        params: dict = {"recipient": [self.account], "message": plain_text}
        if style_ranges:
            params["textStyle"] = style_ranges
        files = _attachment_files(attachments) if attachments not in (None, []) else []
        if files:
            params["attachment"] = [name for name, _ in files]
        await self._apply_send_options(params, **options)
        quote_timestamp = options.get("quote_timestamp")
        return await self._send_and_store(params, self.account, lambda ts: Message(
            id=f"sent_{ts}_{self.account}",
            sender=self.account,
            recipient=self.account,
            body=plain_text,
            timestamp=datetime.fromtimestamp(ts / 1000),
            quote_id=str(quote_timestamp) if quote_timestamp else None,
            extras={"files": [os.path.basename(name) for name, _ in files]} if files else {},
        ), files)

    async def send_attachment(
        self,
        recipient: str | None,
        path: str | list[str],
        caption: str = "",
        view_once: bool = False,
        username: str | None = None,
        **options,
    ) -> SendResult:
        target = _direct_target(recipient, username)
        dest = recipient or username
        await self._rate_limiter.acquire()
        files = _attachment_files(path)
        params: dict = {**target, "attachment": [name for name, _ in files]}
        if caption:
            params["message"] = caption
        if view_once:
            params["viewOnce"] = True
        await self._apply_send_options(params, **options)
        return await self._send_and_store(params, dest, lambda ts: Message(
            id=f"sent_{ts}_{dest}",
            sender=self.account,
            recipient=dest,
            body=caption,
            timestamp=datetime.fromtimestamp(ts / 1000),
            extras={"files": [os.path.basename(name) for name, _ in files]},
        ), files)

    async def send_group_attachment(
        self,
        group_id: str,
        path: str | list[str],
        caption: str = "",
        view_once: bool = False,
        **options,
    ) -> SendResult:
        await self._rate_limiter.acquire()
        files = _attachment_files(path)
        params: dict = {"groupId": group_id, "attachment": [name for name, _ in files]}
        if caption:
            params["message"] = caption
        if view_once:
            params["viewOnce"] = True
        await self._apply_send_options(params, **options)
        return await self._send_and_store(params, group_id, lambda ts: Message(
            id=f"sent_{ts}_{group_id}",
            sender=self.account,
            body=caption,
            timestamp=datetime.fromtimestamp(ts / 1000),
            group_id=group_id,
            is_read=True,  # sent by us, already "read"
            extras={"files": [os.path.basename(name) for name, _ in files]},
        ), files)

    async def send_story(
        self, path: str, group_id: str | None = None, allow_replies: bool = True
    ) -> SendResult:
        """Post an image/video story to My Story, or to a group's story."""
        await self._rate_limiter.acquire()
        if group_id == "":
            raise SignalError("group_id is empty; leave it out to post to My Story")
        files = _attachment_files([path])
        params: dict = {"attachment": files[0][0]}
        if group_id:
            params["groupId"] = group_id
        if not allow_replies:
            params["noReplies"] = True
        ts, confirmed = _sent_timestamp(await self._rpc("sendStory", params))
        return SendResult(timestamp=ts, recipient=group_id or "my_story", success=True,
                          files=_file_report(files), confirmed=confirmed)

    async def send_sticker(
        self, recipient: str, pack_id: str, sticker_id: int
    ) -> SendResult:
        """Send a sticker to a contact."""
        _validate_e164(recipient)
        await self._rate_limiter.acquire()
        params: dict = {
            "recipient": [recipient],
            "sticker": f"{pack_id}:{sticker_id}",
        }
        return await self._send_and_store(params, recipient, lambda ts: Message(
            id=f"sent_{ts}_{recipient}",
            sender=self.account,
            recipient=recipient,
            body=f"[sticker {pack_id}:{sticker_id}]",
            timestamp=datetime.fromtimestamp(ts / 1000),
        ))

    async def send_group_sticker(
        self, group_id: str, pack_id: str, sticker_id: int
    ) -> SendResult:
        """Send a sticker to a group."""
        await self._rate_limiter.acquire()
        params: dict = {
            "groupId": group_id,
            "sticker": f"{pack_id}:{sticker_id}",
        }
        return await self._send_and_store(params, group_id, lambda ts: Message(
            id=f"sent_{ts}_{group_id}",
            sender=self.account,
            body=f"[sticker {pack_id}:{sticker_id}]",
            timestamp=datetime.fromtimestamp(ts / 1000),
            group_id=group_id,
            is_read=True,  # sent by us, already "read"
        ))

    def list_attachments(self) -> list[dict]:
        """List all downloaded attachments in the attachments directory."""
        att_dir = ATTACHMENT_DIR
        if not att_dir.exists():
            return []
        files = []
        for p in sorted(att_dir.iterdir()):
            if p.is_file():
                stat = p.stat()
                files.append({
                    "filename": p.name,
                    "path": str(p),
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                })
        return files

    async def get_attachment(self, filename: str) -> dict:
        """Get info about a downloaded attachment by filename.

        If it isn't in ATTACHMENT_DIR, ask signal-cli for it by attachment id
        (signal-cli's getAttachment reads its own attachment store) and save it there.
        """
        att_dir = ATTACHMENT_DIR
        # Resolve to prevent path traversal (e.g. "../secret")
        path = (att_dir / filename).resolve()
        if path.parent != att_dir.resolve():
            raise SignalError(f"Invalid attachment filename: {filename}")
        if not path.is_file():
            await self.ensure_daemon()
            try:
                result = await self._rpc("getAttachment", {"id": filename})
            except SignalError as e:
                raise SignalError(f"Attachment not found: {filename} ({e})") from e
            if not (result or {}).get("data"):
                raise SignalError(f"Attachment not found: {filename}")
            data = base64.b64decode(result["data"])
            ensure_attachment_dir()
            await asyncio.to_thread(path.write_bytes, data)
        stat = path.stat()
        return {
            "filename": path.name,
            "path": str(path),
            "size": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
        }

    async def set_typing(
        self, recipient: str | None = None, stop: bool = False, group_id: str | None = None
    ) -> None:
        if not recipient and not group_id:
            raise SignalError("Either recipient or group_id must be provided")
        params: dict = {}
        if recipient:
            params["recipient"] = [recipient]
        if group_id:
            params["groupId"] = group_id
        # SendTypingCommand reads a boolean "stop"; there is no "action" param.
        if stop:
            params["stop"] = True
        await self._rpc("sendTyping", params)

    async def react_to_message(
        self,
        target_author: str,
        target_timestamp: int,
        emoji: str,
        recipient: str | None = None,
        group_id: str | None = None,
        remove: bool = False,
    ) -> None:
        _one_conversation(recipient, group_id)
        params: dict = {
            "emoji": emoji,
            "targetAuthor": target_author,
            "targetTimestamp": target_timestamp,
            "remove": remove,
        }
        if group_id:
            params["groupId"] = group_id
        else:
            params["recipient"] = [recipient]
        await self._rpc("sendReaction", params)

    async def receive_messages(self, timeout: int = 5, max_messages: int | None = None) -> list[Message]:
        """Poll for new messages and persist them to local store."""
        return await self.receive(timeout=timeout, max_messages=max_messages)

    async def receive(
        self, timeout: int = 5, max_messages: int | None = None, wait_for_lock: float = 0.0, **ignore_flags
    ) -> list[Message]:
        """Receive through the daemon or directly; returns newly stored messages plus receipts.

        Asks the daemon if one answers, else runs `signal-cli receive`; it never starts or stops
        a daemon. ignore_* with a daemon answering raises SignalError. wait_for_lock: seconds to wait while another process starts, stops or receives
        before raising ReceiveBusyError. ignore_flags: signal-cli's ignore-* switches, for the
        direct receive only (a daemon takes them when it starts).
        """
        if unknown := set(ignore_flags) - set(_IGNORE_FLAGS):
            raise TypeError(f"unknown receive options: {', '.join(sorted(unknown))}")
        limit = max_messages or _RECEIVE_BATCH
        ignored = [name for name in _IGNORE_FLAGS if ignore_flags.get(name)]
        try:
            async with _account_lock(wait_for_lock):
                daemon = await self._daemon_alive()
                if daemon and ignored:  # a daemon takes these when it starts; receiving anyway would ignore them
                    raise SignalError(
                        f"{', '.join(ignored)} can't be honoured while a signal-cli daemon is running. "
                        "Nothing was received: call again without them, or stop the daemon first.")
                # the thread can't be stopped, so the lock is not let go before it ends
                replayed = await _finish(asyncio.to_thread(self._replay_failed))
                try:
                    if daemon:
                        messages = await self._receive_from_daemon(timeout, limit)
                    else:
                        flags = [f"--{name.replace('_', '-')}" for name in ignored]
                        messages = await self._receive_with_signal_cli(timeout, limit, flags)
                except SignalError as e:
                    e.received = replayed + getattr(e, "received", [])
                    raise
                return replayed + messages
        except _config.LockBusy:
            raise ReceiveBusyError(
                "another signal-mcp process is receiving, or starting or stopping the daemon") from None

    async def receive_direct(
        self,
        timeout: int = 5,
        max_messages: int | None = None,
        ignore_attachments: bool = False,
        ignore_stories: bool = False,
        ignore_avatars: bool = False,
        ignore_stickers: bool = False,
    ) -> list[Message]:
        """receive(), with the direct receive's options spelled out."""
        return await self.receive(
            timeout=timeout, max_messages=max_messages, ignore_attachments=ignore_attachments,
            ignore_stories=ignore_stories, ignore_avatars=ignore_avatars, ignore_stickers=ignore_stickers,
        )

    async def _daemon_receive_rpc(self, timeout: int, limit: int) -> list:
        """The daemon's `receive`, without a read timeout: it acknowledges what it takes, so an
        abandoned call loses it. Given up only when the daemon stops answering other requests, or
        past the longest the call can legitimately last, so a hung one does not keep the account
        lock for ever."""
        # ReceiveParams only has timeout (the quiet time that ends the call) and maxMessages.
        call = asyncio.ensure_future(self._rpc(
            "receive", {"timeout": timeout, "maxMessages": limit}, timeout=None, restart=False))
        bound = _receive_bound(timeout, limit)
        give_up = _clock() + bound
        lost = 0
        while not (await asyncio.wait([call], timeout=max(0.0, min(_RECEIVE_PING, give_up - _clock()))))[0]:
            lost = 0 if await self._daemon_alive() else lost + 1
            if lost >= _RECEIVE_PINGS_LOST:
                why = "the signal-cli daemon stopped answering during the receive"
            elif _clock() >= give_up:
                why = f"the signal-cli daemon did not finish the receive within {bound:g}s"
            else:
                continue
            call.cancel()
            await asyncio.wait([call])
            raise SignalError(f"{why}; restart it (signal-mcp stop, then signal-mcp daemon)")
        return call.result()

    async def _receive_from_daemon(self, timeout: int, limit: int) -> list[Message]:
        return await _finish(self._fetch_from_daemon(timeout, limit))

    async def _fetch_from_daemon(self, timeout: int, limit: int) -> list[Message]:
        try:
            result = await self._daemon_receive_rpc(timeout, limit)
        except SignalError as e:
            if "already being received" in str(e):
                self.daemon_receive_mode = "on-start"
                raise DaemonAutoReceiveError(_AUTO_RECEIVE) from e
            raise
        self.daemon_receive_mode = "manual"
        messages = []
        for envelope in result if isinstance(result, list) else []:
            msg = await asyncio.to_thread(self._handle_envelope, envelope)
            if msg:
                messages.append(msg)
        return messages

    async def _receive_with_signal_cli(self, timeout: int, limit: int, flags: list[str]) -> list[Message]:
        """Run `signal-cli receive`, handling each envelope as it is printed.

        signal-cli has acknowledged what it prints, so whatever was read stays stored however the
        process ends.
        """
        args = ["receive", "--timeout", str(timeout), "--max-messages", str(limit), *flags]
        try:
            proc = await asyncio.create_subprocess_exec(
                "signal-cli", "-u", self.account, "-o", "json", *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_LINE_LIMIT,
            )
        except FileNotFoundError:
            raise SignalCliNotFoundError(signal_cli_not_found_message()) from None

        messages: list[Message] = []
        storing: asyncio.Future | None = None

        async def handle(raw: bytes) -> None:
            nonlocal storing
            storing = asyncio.ensure_future(
                asyncio.to_thread(self._handle_line, raw.decode(errors="replace")))
            if msg := await asyncio.shield(storing):
                messages.append(msg)

        async def drain() -> None:
            """signal-cli has acknowledged what it printed: end it and store what is still unread."""
            if storing is not None:
                await asyncio.wait([storing])
            if proc.returncode is None:  # hung, or we were cancelled
                await _kill_process_tree(proc)
            with contextlib.suppress(asyncio.TimeoutError):
                while True:
                    try:
                        line = await asyncio.wait_for(proc.stdout.readline(), 5)
                    except ValueError:
                        continue
                    if not line:
                        return
                    await handle(line)

        def saved() -> str:
            count = sum(not m.receipt_type for m in messages)
            return f"{count} new message{'' if count == 1 else 's'} read before that {'was' if count == 1 else 'were'} saved"

        errors = asyncio.ensure_future(proc.stderr.read())
        timed_out = False
        quiet = timeout + _RECEIVE_GRACE  # --timeout is the silence that ends it, so time each line
        try:
            while True:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), quiet)
                except ValueError:  # longer than _LINE_LIMIT; the reader has dropped it
                    logger.error("signal-cli printed a line longer than %s bytes; it was dropped", _LINE_LIMIT)
                    continue
                if not line:
                    break
                await handle(line)
            await asyncio.wait_for(proc.wait(), quiet)
            stderr = await asyncio.wait_for(errors, quiet)
        except asyncio.TimeoutError:
            timed_out = True  # e.g. waiting for the config lock a daemon holds, which it does forever
        finally:
            try:
                await _finish(drain())
            finally:
                errors.cancel()

        if timed_out:
            error = SignalError(
                f"signal-cli receive did not finish within {quiet:g}s "
                f"(another signal-cli instance probably holds the account lock); {saved()}")
        elif proc.returncode != 0:
            error = SignalError(
                f"signal-cli receive failed: {stderr.decode(errors='replace').strip()}; {saved()}")
        else:
            return messages
        error.received = messages  # stored already: the watcher still prints and posts them
        raise error

    def _handle_envelope(self, envelope: dict) -> Message | None:
        """Apply one received envelope to the store; every receive path goes through here.

        Returns the message if it is new (or a receipt), else None. Never raises: an envelope
        that can't be processed is kept aside and the batch goes on.
        """
        for left in reversed(range(_HANDLE_ATTEMPTS)):
            try:
                msg = self._apply_envelope(envelope)
                if _config.FAILED_ENVELOPES_FILE.exists():
                    _keep_failed_envelope(json.dumps(envelope), None, self.account)
                return msg
            except Exception as e:
                if not (left and _store.is_busy(e)):
                    _keep_failed_envelope(json.dumps(envelope), e)
                    return None
                time.sleep(_BUSY_PAUSE)

    def _apply_envelope(self, envelope: dict) -> Message | None:
        """_handle_envelope without the safety net: raises if the envelope can't be processed."""
        data = envelope.get("envelope", envelope)
        sent = (data.get("syncMessage") or {}).get("sentMessage") or {}
        # which number and UUID are one account: only an envelope says, and Signal Desktop has UUIDs
        _store.save_alias(data.get("sourceNumber"), data.get("sourceUuid"))
        _store.save_alias(sent.get("destinationNumber"), sent.get("destinationUuid"))
        edit = (data.get("editMessage") or (data.get("dataMessage") or {}).get("editMessage")
                or sent.get("editMessage"))
        if edit:
            return self._apply_edit(data, edit, sent if sent.get("editMessage") else None)
        if self._apply_delete(envelope):
            return None
        msg = self._parse_envelope(envelope, dedup=True)
        if msg and not msg.receipt_type and not _store.save_message(msg, self.account):
            return None
        return msg

    def _replay_failed(self) -> list[Message]:
        """Try the envelopes set aside earlier again; the caller holds the account lock.

        Lines that can now be processed are removed, broken ones stay, a busy store ends the
        attempt. The file stays locked throughout, so deleting messages waits for it and nothing
        the user removed is stored again.
        """
        path = _config.FAILED_ENVELOPES_FILE
        messages, kept = [], []
        try:
            if not path.exists():
                return []
            with _store.failed_envelopes_lock():
                lines = path.read_bytes().splitlines() if path.exists() else []
                for number, line in enumerate(lines):
                    try:
                        envelope = json.loads(line)
                        msg = self._apply_envelope(envelope)
                    except Exception as e:
                        if _store.is_busy(e):
                            kept += lines[number:]
                            break
                        kept.append(line)
                    else:
                        if msg:
                            messages.append(msg)
                        if _waits_for(kept, envelope, self.account):
                            kept.append(line)
                if len(kept) < len(lines):
                    _store.rewrite_failed_envelopes(kept)
        except (OSError, _config.LockBusy) as e:  # tried again next time; the store drops repeats
            logger.error("could not replay %s: %s", path, e)
        return messages

    def _apply_edit(self, data: dict, edit: dict, sync: dict | None) -> Message | None:
        """Change the stored body of the edited message; store the edit itself if we never had it.

        sync: the sentMessage, for an edit we made on another device.
        """
        target = edit.get("targetSentTimestamp")
        new = edit.get("dataMessage") or {}
        if not target:
            return None
        authors = ([self.account] if sync
                   else [data.get("source"), data.get("sourceNumber"), data.get("sourceUuid")])
        if _store.update_message_body(target, new.get("message") or "", authors):
            return None
        original = {**new, "timestamp": target}
        if sync:
            original |= {k: sync[k] for k in ("destination", "destinationNumber") if k in sync}
            envelope = {"timestamp": target, "syncMessage": {"sentMessage": original}}
        else:
            envelope = {k: data[k] for k in ("source", "sourceNumber") if k in data}
            envelope |= {"timestamp": target, "dataMessage": original}
        msg = self._parse_envelope(envelope)
        if not msg:
            return None
        msg.extras["edited"] = True
        return msg if _store.save_message(msg, self.account) else None

    def _apply_delete(self, envelope: dict) -> bool:
        """Flag the stored target of a remoteDelete/adminDelete. True if envelope was one.

        The body is kept: the store is the owner's local archive and a delete-for-everyone
        must not silently destroy it; the flag lets tools show the message as deleted.
        """
        data = envelope.get("envelope", envelope)
        dm = data.get("dataMessage")
        senders = [data.get("source"), data.get("sourceNumber"), data.get("sourceUuid")]
        if not dm:
            dm = (data.get("syncMessage") or {}).get("sentMessage")
            senders = [self.account]
        dm = dm or {}
        if remote := dm.get("remoteDelete"):
            _store.mark_deleted(
                # signal-cli 0.14.9 renamed timestamp to targetTimestamp and deprecated the old one
                remote.get("targetTimestamp") or remote.get("timestamp"),
                senders,
                {"remote_deleted": True},
            )
            return True
        if admin := dm.get("adminDelete"):
            _store.mark_deleted(
                admin.get("targetSentTimestamp"),
                [admin.get("targetAuthorNumber"), admin.get("targetAuthorUuid")],
                {"admin_deleted_by": next((s for s in senders if s), "")},
            )
            return True
        return False

    def _handle_line(self, line: str) -> Message | None:
        """One line of `signal-cli -o json receive`."""
        if not line.strip():
            return None
        try:
            envelope = json.loads(line)
        except ValueError as e:  # e.g. cut off when signal-cli was killed
            _keep_failed_envelope(line, e)
            return None
        return self._handle_envelope(envelope)

    def _parse_envelope(self, envelope: dict, dedup: bool = False) -> Message | None:
        """The message in *envelope*, its attachments copied. dedup: don't copy what the stored
        copy of the message already has."""
        data = envelope.get("envelope", envelope)
        sender = data.get("source", "") or data.get("sourceNumber", "")
        ts_ms = data.get("timestamp", 0)

        # Delivery/read receipts
        receipt = data.get("receiptMessage")
        if receipt:
            receipt_type = receipt.get("type", "DELIVERY")
            return Message(
                id=f"receipt_{ts_ms}_{sender}",
                sender=sender,
                body="",
                timestamp=datetime.fromtimestamp(ts_ms / 1000),
                receipt_type=receipt_type,
            )

        # Typing indicators and call messages — acknowledge but don't store
        if data.get("typingMessage") or data.get("callMessage"):
            return None

        # Sync messages: sent from a linked device — store as outgoing
        sync = data.get("syncMessage")
        if sync:
            sent = sync.get("sentMessage")
            if not sent or sent.get("remoteDelete") or sent.get("adminDelete") or sent.get("reaction"):
                return None  # read/delivered sync, a delete or a reaction — not a message we store
            data_message = sent
            sender = self.account  # it was sent by us
            ts_ms = sent.get("timestamp", ts_ms)
            recipient = sent.get("destination") or sent.get("destinationNumber")
            quote = data_message.get("quote") or {}
            msg = Message(
                id=str(ts_ms),
                sender=sender,
                recipient=recipient,
                body=data_message.get("message", "") or "",
                timestamp=datetime.fromtimestamp(ts_ms / 1000),
                group_id=data_message.get("groupInfo", {}).get("groupId"),
                quote_id=str(quote["id"]) if quote.get("id") else None,
                is_read=True,  # sent by us, already "read"
                expires_in_seconds=data_message.get("expiresInSeconds") or None,
                extras=_parse_extras(data_message),
            )
            return self._with_attachments(msg, data_message, dedup)

        data_message = data.get("dataMessage")
        if not data_message:
            return None

        # Reaction envelopes: someone reacted to a message — don't store as text.
        # Deletes are applied to their target message by the receive loops instead.
        if (data_message.get("reaction") or data_message.get("remoteDelete")
                or data_message.get("adminDelete")):
            return None

        ts_ms = data_message.get("timestamp", ts_ms)
        quote = data_message.get("quote") or {}
        msg = Message(
            id=str(ts_ms),
            sender=sender,
            body=data_message.get("message", "") or "",
            timestamp=datetime.fromtimestamp(ts_ms / 1000),
            group_id=data_message.get("groupInfo", {}).get("groupId"),
            quote_id=str(quote["id"]) if quote.get("id") else None,
            expires_in_seconds=data_message.get("expiresInSeconds") or None,
            view_once=bool(data_message.get("viewOnce", False)),
            extras=_parse_extras(data_message),
        )
        return self._with_attachments(msg, data_message, dedup)

    def _with_attachments(self, msg: Message, data_message: dict, dedup: bool) -> Message:
        if data_message.get("attachments"):
            have = _store.stored_attachment_paths(msg, self.account) if dedup else set()
            msg.attachments = self._parse_attachments(data_message, have)
        return msg

    def _parse_attachments(self, data_message: dict, have: set[str] = frozenset()) -> list[Attachment]:
        """Extract and copy attachments from a dataMessage/sentMessage dict, except the files in *have*."""
        attachments = []
        for att in data_message.get("attachments", []):
            # signal-cli's "filename" is the sender's original file name, not a path;
            # the downloaded file lives in its attachments dir under the attachment id.
            att_id = att.get("id")
            local_path = None
            if att_id:
                name = Path(att_id).name
                dest = ensure_attachment_dir() / name
                if str(dest) in have and dest.exists():
                    local_path = str(dest)
                else:
                    try:
                        shutil.copy2(SIGNAL_CLI_ATTACHMENTS_DIR / name, dest)
                        local_path = str(dest)
                    except OSError:
                        logger.warning("Failed to copy attachment %r into %s", name, dest)
            attachments.append(Attachment(
                content_type=att.get("contentType", "application/octet-stream"),
                filename=att.get("filename") or "",
                local_path=local_path,
                size=att.get("size"),
                width=att.get("width"),
                height=att.get("height"),
                caption=att.get("caption"),
                id=att_id,
            ))
        return attachments

    # ── Contact name resolution ───────────────────────────────────────────────

    @_starts_no_daemon
    async def _ensure_contact_cache(self) -> None:
        """Load contacts into module-level cache.

        Only marks the cache as loaded on success — failures allow retry on
        next call so a cold-start race (daemon not yet up) doesn't permanently
        freeze the cache empty.  Cache expires after _CACHE_TTL seconds so
        contact name changes are picked up mid-session.
        """
        global _contact_cache, _contact_cache_loaded, _contact_cache_at
        now = time.monotonic()
        if _contact_cache_loaded and (now - _contact_cache_at) < _CACHE_TTL:
            return
        def fill_gap(key: str, name: str) -> None:
            existing = _contact_cache.get(key)
            if not existing or existing == key:
                _contact_cache[key] = name

        try:
            contacts = await self.list_contacts()
            for c in contacts:
                # given/family names may be the other party's profile, so they don't count
                owner_set = c.display_name in ((c.nick_name or "").strip(), (c.name or "").strip())
                for key in (c.number, c.uuid):
                    if not key:
                        continue
                    _contact_cache[key] = c.display_name
                    if owner_set:
                        _owner_set_names[key] = c.display_name
                    else:
                        _owner_set_names.pop(key, None)
            # Signal Desktop (via import_desktop/sync_desktop) often knows more
            # people by name than have been pushed into signal-cli's own contact
            # list. Fill gaps only — signal-cli's own name (or a manual
            # update_contact) always wins. A signal-cli contact with no real name
            # set has display_name == its own number/uuid, which counts as a gap.
            desktop_names = await asyncio.to_thread(_store.get_conversation_names, "direct")
            for conv_id, name in desktop_names.items():
                fill_gap(conv_id, name)
            # Recipients outside the address book (e.g. fellow group members)
            # only carry a profile name; use it as the last resort so group
            # senders don't show up as bare UUIDs.
            for c in await self.list_contacts(all_recipients=True):
                name = c.display_name
                if not name or name == c.number:
                    continue
                for key in (c.number, c.uuid):
                    if key:
                        fill_gap(key, name)
            _contact_cache_loaded = True   # only set on success
            _contact_cache_at = time.monotonic()
        except SignalError:
            pass  # will retry on next call

    @_starts_no_daemon
    async def _ensure_group_cache(self) -> None:
        """Load group names into module-level cache (TTL same as contact cache)."""
        global _group_cache, _group_cache_loaded, _group_cache_at
        now = time.monotonic()
        if _group_cache_loaded and (now - _group_cache_at) < _CACHE_TTL:
            return
        try:
            groups = await self.list_groups()
            for g in groups:
                if g.id:
                    _group_cache[g.id] = g.name or g.id
            _group_cache_loaded = True
            _group_cache_at = time.monotonic()
        except SignalError:
            pass

    async def _ensure_caches(self) -> None:
        """Load contact and group name caches concurrently (parallel RPC calls)."""
        await asyncio.gather(
            self._ensure_contact_cache(),
            self._ensure_group_cache(),
        )

    def resolve_name(self, number: str) -> str:
        """Return display name for a number, or the number itself if unknown."""
        return _contact_cache.get(number, number)

    def name_source(self, ident: str) -> str | None:
        """Where the cached name of *ident* comes from: "contact" if the owner set it, "profile"
        if it may be self-chosen (also any Signal Desktop name), None if there is no name."""
        name = _contact_cache.get(ident)
        if not name or name == ident:
            return None
        return "contact" if _owner_set_names.get(ident) == name else "profile"

    def resolve_group_name(self, group_id: str) -> str:
        """Return group name for a group_id, or the group_id itself if unknown."""
        return _group_cache.get(group_id, group_id)

    def _enrich_message(self, msg: Message) -> dict:
        """Convert message to dict and add resolved display names."""
        d = msg.to_dict()
        d["sender_name"] = self.resolve_name(msg.sender)
        if msg.recipient:
            d["recipient_name"] = self.resolve_name(msg.recipient)
        if msg.group_id:
            d["group_name"] = self.resolve_group_name(msg.group_id)
        if mentions := msg.extras.get("mentions"):
            d["mentions"] = [
                m | {"name": self.resolve_name(m.get("number") or m.get("uuid") or "")}
                for m in mentions
            ]
            d["body_resolved"] = _resolve_mentions(msg.body, mentions, self.resolve_name)
        return d

    # ── Contacts ──────────────────────────────────────────────────────────────

    async def list_contacts(
        self,
        search: str | None = None,
        all_recipients: bool = False,
        blocked: bool | None = None,
    ) -> list[Contact]:
        params: dict = {}
        if all_recipients:
            params["allRecipients"] = True
        if blocked is not None:
            params["blocked"] = blocked
        result = await self._rpc("listContacts", params or None)
        if not isinstance(result, list):
            raise SignalError(f"listContacts returned unexpected result: {result!r}")
        contacts = []
        for c in result:
            profile = c.get("profile") or {}
            contacts.append(Contact(
                number=c.get("number") or "",
                uuid=c.get("uuid"),
                name=(c.get("name") or "").strip() or None,
                given_name=(profile.get("givenName") or c.get("givenName") or "").strip() or None,
                family_name=(profile.get("familyName") or c.get("familyName") or "").strip() or None,
                profile_name=None,
                about=(profile.get("about") or c.get("about") or "").strip() or None,
                blocked=c.get("isBlocked", False),
                username=c.get("username") or None,
                nick_name=(c.get("nickName") or "").strip() or None,
                nick_given_name=(c.get("nickGivenName") or "").strip() or None,
                nick_family_name=(c.get("nickFamilyName") or "").strip() or None,
                note=(c.get("note") or "").strip() or None,
                about_emoji=profile.get("aboutEmoji") or None,
                has_avatar=bool(profile.get("hasAvatar")),
                is_archived=bool(c.get("isArchived")),
                is_hidden=bool(c.get("isHidden")),
                profile_sharing=bool(c.get("profileSharing")),
                unregistered=bool(c.get("unregistered")),
                message_expiration_time=c.get("messageExpirationTime") or 0,
            ))
        if search:
            q = search.lower()
            contacts = [
                c for c in contacts
                if q in (c.number or "").lower()
                or q in (c.name or "").lower()
                or q in (c.given_name or "").lower()
                or q in (c.family_name or "").lower()
                or q in (c.nick_name or "").lower()
                or q in (c.username or "").lower()
            ]
        return contacts

    async def get_profile(self, number: str) -> Contact:
        # getUserStatus only knows registration state; the profile (name, about) lives in
        # the contact list, including non-contacts when all_recipients is set.
        for contact in await self.list_contacts(all_recipients=True):
            if contact.number == number:
                return contact
        result = await self._rpc("getUserStatus", {"recipient": [number]})
        entries = result if isinstance(result, list) else [result]
        for entry in entries:
            if entry.get("number") == number or entry.get("uuid"):
                profile = entry.get("profile") or {}
                return Contact(
                    number=number,
                    uuid=entry.get("uuid"),
                    name=(entry.get("name") or "").strip() or None,
                    given_name=(profile.get("givenName") or "").strip() or None,
                    family_name=(profile.get("familyName") or "").strip() or None,
                )
        return Contact(number=number)

    async def block_contact(self, number: str) -> None:
        await self._rpc("block", {"recipient": [number]})

    async def unblock_contact(self, number: str) -> None:
        await self._rpc("unblock", {"recipient": [number]})

    async def remove_contact(self, number: str, forget: bool = False, hide: bool = False) -> None:
        if forget and hide:
            raise SignalError("forget and hide are mutually exclusive")
        params: dict = {"recipient": number}
        if forget:
            params["forget"] = True
        if hide:
            params["hide"] = True
        await self._rpc("removeContact", params)

    async def update_profile(self, **fields) -> None:
        await self._rpc("updateProfile", profile_params(**fields))

    # ── Groups ────────────────────────────────────────────────────────────────

    async def list_groups(self, group_id: str | None = None) -> list[Group]:
        result = await self._rpc("listGroups", {"groupId": [group_id]} if group_id else None)
        if not isinstance(result, list):
            raise SignalError(f"listGroups returned unexpected result: {result!r}")

        def _members(raw: list) -> list[GroupMember]:
            return [
                GroupMember(
                    uuid=m.get("uuid", ""),
                    number=m.get("number"),
                    is_admin=m.get("isAdmin", False),
                    label=m.get("label") or None,
                    label_emoji=m.get("labelEmoji") or None,
                )
                for m in raw or []
                if m.get("uuid")
            ]

        groups = []
        for g in result:
            admin_uuids = [a.get("uuid", "") for a in g.get("admins", [])]
            groups.append(Group(
                id=g.get("id") or "",
                name=g.get("name") or "",
                members=_members(g.get("members", [])),
                description=g.get("description") or None,
                is_blocked=g.get("isBlocked", False),
                is_member=g.get("isMember", True),
                admins=admin_uuids,
                invite_link=g.get("groupInviteLink") or None,
                pending_members=_members(g.get("pendingMembers", [])),
                requesting_members=_members(g.get("requestingMembers", [])),
                banned=_members(g.get("banned", [])),
                permission_add_member=g.get("permissionAddMember"),
                permission_edit_details=g.get("permissionEditDetails"),
                permission_send_message=g.get("permissionSendMessage"),
                message_expiration_time=g.get("messageExpirationTime") or 0,
                is_terminated=g.get("isTerminated", False),
            ))
        return groups

    async def create_group(
        self,
        name: str,
        members: list[str],
        description: str | None = None,
        avatar_path: str | None = None,
    ) -> dict:
        """Create a new Signal group. Returns the new group info."""
        check_members(members)
        params: dict = {"name": name, "member": members}
        if description:
            params["description"] = description
        if avatar_path is not None:
            params["avatar"] = _checked_send_path(avatar_path)
        try:
            result = await self._rpc("updateGroup", params)
        except PartialDeliveryError as e:
            group = (e.result or {}).get("groupId") if isinstance(e.result, dict) else None
            raise PartialDeliveryError(
                f"The group was created{f' (group_id {group})' if group else ''}: do not create it again. {e}",
                e.result) from e
        except RecipientFailureError as e:
            group = e.result.get("groupId") if isinstance(e.result, dict) else None
            raise SignalError(
                f"The group may already have been created{f' (group_id {group})' if group else ''}: check "
                f"list_groups before creating it again. {e}") from e
        if not isinstance(result, dict):
            raise SignalError(f"updateGroup returned unexpected result: {result!r}")
        return result

    async def update_group(self, group_id: str, **changes) -> None:
        """Update group properties (name, description, members, admins, expiry timer, invite link)."""
        await self._rpc("updateGroup", group_update_params(group_id, **changes))

    async def join_group(self, uri: str) -> dict:
        """Join a group via invite link URI."""
        result = await self._rpc("joinGroup", {"uri": uri})
        if not isinstance(result, dict):
            raise SignalError(f"joinGroup returned unexpected result: {result!r}")
        return result

    async def list_devices(self) -> list[dict]:
        """List all linked devices on this account."""
        result = await self._rpc("listDevices")
        return result if isinstance(result, list) else [result] if result else []

    async def add_device(self, uri: str) -> None:
        """Link a new device using a device link URI (from signal-cli link output)."""
        await self._rpc("addDevice", {"uri": uri})

    async def remove_device(self, device_id: int) -> None:
        """Unlink a device by its ID (get IDs from list_devices)."""
        await self._rpc("removeDevice", {"deviceId": device_id})

    # ── History & Search ──────────────────────────────────────────────────────

    async def get_conversation(
        self, recipient: str, limit: int = 50, offset: int = 0, since: datetime | None = None,
        mark_read: bool = True,
    ) -> list[Message]:
        messages = await asyncio.to_thread(
            _store.get_conversation, recipient, limit=limit, offset=offset, since=since,
            own_number=self.account,
        )
        # Auto-mark received messages as read (like every Signal client does)
        unread_ids = [m.id for m in messages if not m.is_read and m.sender != self.account]
        if mark_read and unread_ids:
            await asyncio.to_thread(_store.mark_as_read, unread_ids)
            for m in messages:
                if m.id in unread_ids:
                    m.is_read = True
        return messages

    async def search_messages(
        self, query: str, limit: int = 50, offset: int = 0, sender: str | None = None,
        since: datetime | None = None, until: datetime | None = None,
    ) -> list[Message]:
        return await asyncio.to_thread(
            _store.search_messages, query, limit=limit, offset=offset, sender=sender,
            since=since, until=until,
        )

    async def list_conversations(self) -> list[dict]:
        await self._ensure_caches()
        convs = await asyncio.to_thread(_store.list_conversations, own_number=self.account)
        for conv in convs:
            if conv["type"] == "direct":
                conv["name"] = self.resolve_name(conv["id"])
            elif conv["type"] == "group":
                conv["name"] = self.resolve_group_name(conv["id"])
        return convs

    async def clear_local_store(self) -> int:
        """Delete all locally stored messages. Returns count deleted."""
        return await asyncio.to_thread(_store.clear_store)

    async def delete_local_messages(self, recipient: str) -> int:
        """Delete locally stored messages for one contact or group. Returns count deleted."""
        return await asyncio.to_thread(
            _store.delete_conversation_messages, recipient, own_number=self.account
        )

    async def export_messages(
        self,
        fmt: str = "json",
        recipient: str | None = None,
        since: datetime | None = None,
    ) -> str:
        """Export messages as JSON or CSV text, with sender/group names resolved."""
        await self._ensure_caches()
        messages = await asyncio.to_thread(
            _store.get_messages_for_export, recipient, since, own_number=self.account
        )
        enriched = [self._enrich_message(m) for m in messages]
        return await asyncio.to_thread(_store.export_messages, fmt, recipient, since, enriched)

    async def get_unread_messages(self, limit: int = 50) -> list[Message]:
        # NOTE: does NOT auto-mark as read — the server handler does that explicitly
        # after trimming the limit+1 probe, preventing the extra message from being
        # silently consumed.
        return await asyncio.to_thread(_store.get_unread_messages, own_number=self.account, limit=limit)

    def get_own_number(self) -> str:
        return self.account

    async def get_user_status(
        self, recipients: list[str] | None = None, usernames: list[str] | None = None
    ) -> list[dict]:
        """Check whether phone numbers and/or usernames are registered Signal users."""
        if not recipients and not usernames:
            raise SignalError("Either recipients or usernames must be provided")
        params: dict = {}
        if recipients:
            params["recipient"] = recipients
        if usernames:
            params["username"] = usernames
        result = await self._rpc("getUserStatus", params)
        if not isinstance(result, list):
            raise SignalError(f"getUserStatus returned unexpected result: {result!r}")
        return result

    async def send_sync_request(self) -> None:
        """Request a sync of messages/contacts/groups from the primary device."""
        await self._rpc("sendSyncRequest")

    # ── Configuration ─────────────────────────────────────────────────────────

    async def update_configuration(
        self,
        read_receipts: bool | None = None,
        typing_indicators: bool | None = None,
        link_previews: bool | None = None,
        unidentified_delivery_indicators: bool | None = None,
    ) -> None:
        """Toggle account-level configuration flags."""
        params: dict = {}
        if read_receipts is not None:
            params["readReceipts"] = read_receipts
        if typing_indicators is not None:
            params["typingIndicators"] = typing_indicators
        if link_previews is not None:
            params["linkPreviews"] = link_previews
        if unidentified_delivery_indicators is not None:
            params["unidentifiedDeliveryIndicators"] = unidentified_delivery_indicators
        if not params:
            raise SignalError("Nothing to change: give at least one setting")
        await self._rpc("updateConfiguration", params)

    # ── Sticker packs ─────────────────────────────────────────────────────────

    async def list_sticker_packs(self) -> list[dict]:
        """List all installed sticker packs."""
        result = await self._rpc("listStickerPacks")
        if not isinstance(result, list):
            raise SignalError(f"listStickerPacks returned unexpected result: {result!r}")
        return result

    async def add_sticker_pack(self, uri: str) -> dict:
        """Install a sticker pack from a signal.art URL.

        Returns {"pack_id": ...} parsed from the URI, so callers don't need a
        separate list_sticker_packs round-trip just to learn the ID they need
        for get_sticker/send_sticker.
        """
        await self._rpc("addStickerPack", {"uri": uri})
        pack_id = parse_qs(urlsplit(uri).fragment).get("pack_id", [None])[0]
        return {"pack_id": pack_id}

    async def get_sticker(self, pack_id: str, sticker_id: int) -> str:
        """Get a single sticker image as a base64-encoded string."""
        result = await self._rpc("getSticker", {"packId": pack_id, "stickerId": sticker_id})
        return self._avatar_data(result)

    async def upload_sticker_pack(self, path: str) -> str:
        """Upload a sticker pack from a local manifest.json or zip file.

        Returns the signal.art URL for the published pack.
        """
        try:
            resolved = str(check_sticker_pack(path)[0])
        except (OSError, ValueError) as e:
            raise SignalError(str(e)) from e
        result = await self._rpc("uploadStickerPack", {"path": resolved})
        if isinstance(result, dict):
            return result.get("url", "") or str(result)
        return str(result) if result else ""

    async def list_accounts(self) -> list[str]:
        """List all phone numbers (accounts) configured in signal-cli."""
        result = await self._rpc("listAccounts")
        if not isinstance(result, list):
            raise SignalError(f"listAccounts returned unexpected result: {result!r}")
        return [entry.get("number") or entry for entry in result if entry]

    async def update_account(
        self,
        device_name: str | None = None,
        discoverable_by_number: bool | None = None,
        number_sharing: bool | None = None,
        username: str | None = None,
        delete_username: bool = False,
        unrestricted_unidentified_sender: bool | None = None,
    ) -> None:
        """Update account-level settings."""
        params: dict = {}
        if device_name is not None:
            params["deviceName"] = device_name
        if discoverable_by_number is not None:
            params["discoverableByNumber"] = discoverable_by_number
        if number_sharing is not None:
            params["numberSharing"] = number_sharing
        if delete_username:
            params["deleteUsername"] = True
        elif username is not None:
            params["username"] = username
        if unrestricted_unidentified_sender is not None:
            params["unrestrictedUnidentifiedSender"] = unrestricted_unidentified_sender
        await self._rpc("updateAccount", params or None)

    async def set_pin(self, pin: str) -> None:
        """Set the Signal registration lock PIN."""
        await self._rpc("setPin", {"pin": pin})

    async def remove_pin(self) -> None:
        """Remove the Signal registration lock PIN."""
        await self._rpc("removePin")

    # ── Streaming receive ─────────────────────────────────────────────────────

    async def receive_stream(self, poll_interval: int = 2):
        """Async generator: yield messages continuously, polling every poll_interval seconds."""
        while True:
            try:
                msgs = await self.receive_messages(timeout=poll_interval)
                for msg in msgs:
                    yield msg
            except asyncio.CancelledError:
                return
            except (DaemonAutoReceiveError, SignalCliNotFoundError):
                raise  # polling again can't help
            except Exception:
                await asyncio.sleep(poll_interval)

    # ── Message actions ───────────────────────────────────────────────────────

    async def delete_message(self, recipient: str, target_timestamp: int) -> None:
        await self._rpc("remoteDelete", {
            "recipient": [recipient],
            "targetTimestamp": target_timestamp,
        })

    async def delete_group_message(self, group_id: str, target_timestamp: int) -> None:
        await self._rpc("remoteDelete", {
            "groupId": group_id,
            "targetTimestamp": target_timestamp,
        })

    async def edit_message(
        self,
        target_timestamp: int,
        message: str,
        recipient: str | None = None,
        group_id: str | None = None,
    ) -> str | None:
        """Edit a previously sent message and update the local store. Returns a warning if only the
        local store could not be updated: the edit itself went out."""
        _one_conversation(recipient, group_id)
        check_edit_text(message)
        # signal-cli has no "editMessage" RPC method: an edit is a normal "send"
        # with editTimestamp set to the timestamp of the original message.
        params: dict = {"editTimestamp": target_timestamp, "message": message}
        if group_id:
            params["groupId"] = group_id
        else:
            params["recipient"] = [recipient]
        partial = None
        try:
            await self._rpc("send", params)
        except PartialDeliveryError as e:
            partial = e  # it reached some recipients, so the stored text follows the edit like a full one
        warning = None
        try:
            await asyncio.to_thread(_store.update_message_body, target_timestamp, message, self.account)
        except Exception as e:
            logger.warning("edited message could not be updated locally: %s", e)
            warning = f"The edit was sent, but it could not be saved in the local store ({e})."
        if partial:
            raise partial
        return warning

    async def send_read_receipt(self, sender: str, timestamps: list[int]) -> None:
        await self._rpc("sendReceipt", {
            "recipient": sender,
            "targetTimestamp": timestamps,
            "type": "read",
        })
        # Mark as read in local store — received message IDs are str(timestamp_ms)
        await asyncio.to_thread(_store.mark_as_read, [str(ts) for ts in timestamps])

    async def set_expiration_timer(
        self, recipient: str | None = None, group_id: str | None = None, expiration: int = 0
    ) -> None:
        """Set disappearing message timer (seconds). 0 disables."""
        _one_conversation(recipient, group_id)
        if group_id:
            await self.update_group(group_id, expiration_seconds=expiration)
        else:
            await self._rpc("updateContact", {
                "recipient": recipient,
                "expiration": expiration,
            })

    async def update_contact(
        self,
        number: str,
        name: str | None = None,
        given_name: str | None = None,
        family_name: str | None = None,
        nick_given_name: str | None = None,
        nick_family_name: str | None = None,
        note: str | None = None,
    ) -> None:
        fields = {
            "name": name,
            "givenName": given_name,
            "familyName": family_name,
            "nickGivenName": nick_given_name,
            "nickFamilyName": nick_family_name,
            "note": note,
        }
        params = {k: v for k, v in fields.items() if v is not None}
        if not params:
            raise SignalError("Provide at least one of name, given_name, family_name, "
                              "nick_given_name, nick_family_name, note")
        await self._rpc("updateContact", {"recipient": number, **params})

    async def leave_group(
        self, group_id: str, admins: list[str] | None = None, delete: bool = False
    ) -> None:
        params: dict = {"groupId": group_id}
        if admins:
            params["admin"] = admins
        if delete:
            params["delete"] = True
        await self._rpc("quitGroup", params)

    async def terminate_group(self, group_id: str) -> None:
        """Permanently end a group for all members (admin only, irreversible)."""
        await self._rpc("terminateGroup", {"groupId": group_id})

    async def pin_message(
        self,
        target_author: str,
        target_timestamp: int,
        recipient: str | None = None,
        group_id: str | None = None,
    ) -> None:
        """Pin a message in a group or DM conversation."""
        _one_conversation(recipient, group_id)
        params: dict = {"targetAuthor": target_author, "targetTimestamp": target_timestamp}
        if group_id:
            params["groupId"] = group_id
        else:
            params["recipient"] = [recipient]
        await self._rpc("sendPinMessage", params)

    async def unpin_message(
        self,
        target_author: str,
        target_timestamp: int,
        recipient: str | None = None,
        group_id: str | None = None,
    ) -> None:
        """Unpin a message in a group or DM conversation."""
        _one_conversation(recipient, group_id)
        params: dict = {"targetAuthor": target_author, "targetTimestamp": target_timestamp}
        if group_id:
            params["groupId"] = group_id
        else:
            params["recipient"] = [recipient]
        await self._rpc("sendUnpinMessage", params)

    async def admin_delete_message(
        self,
        target_author: str,
        target_timestamp: int,
        group_id: str,
    ) -> None:
        """Group admin: delete any message in a group (sendAdminDelete)."""
        await self._rpc("sendAdminDelete", {
            "groupId": group_id,
            "targetAuthor": target_author,
            "targetTimestamp": target_timestamp,
        })

    async def send_contacts_sync(self) -> None:
        """Sync contacts list to all linked devices."""
        await self._rpc("sendContacts")

    async def update_device(self, device_id: int, name: str) -> None:
        """Rename a linked device."""
        await self._rpc("updateDevice", {"deviceId": device_id, "deviceName": name})

    # ── Local store extras ────────────────────────────────────────────────────

    async def mark_as_unread(self, message_ids: list[str]) -> None:
        """Mark messages as unread in the local store."""
        await asyncio.to_thread(_store.mark_as_unread, message_ids)

    # ── Avatar ────────────────────────────────────────────────────────────────

    async def get_avatar(self, identifier: str) -> str:
        """Get avatar for a contact (phone number) or group (group_id) as base64.

        Returns the base64-encoded image string, or empty string if none.
        """
        # GetAvatarCommand reads exactly one of: profile, contact, group-id (not "recipient").
        # Base64 group IDs can themselves start with "+", so match a full E.164
        # phone number rather than just checking the leading character.
        if not _E164_RE.match(identifier):
            return self._avatar_data(await self._rpc("getAvatar", {"groupId": identifier}))
        # The contact's own profile photo is what people mean; the locally set "contact"
        # avatar is only a fallback.
        for kind in ("profile", "contact"):
            try:
                return self._avatar_data(await self._rpc("getAvatar", {kind: identifier}))
            except SignalError as e:
                if "Could not find avatar" not in str(e):
                    raise
        return ""

    @staticmethod
    def _avatar_data(result) -> str:
        """base64 image from a getAvatar/getSticker reply: signal-cli's JsonAttachmentData
        puts it under "data" (older code here read "base64", which never existed)."""
        if isinstance(result, dict):
            return result.get("data") or result.get("base64") or ""
        return str(result) if result else ""

    async def send_message_request_response(
        self, sender: str, accept: bool
    ) -> None:
        """Accept or decline a message request from an unknown contact.

        Signal requires this before you can reply to someone not in your contacts.
        accept=True to accept (start chatting), accept=False to decline/block.
        """
        await self._rpc("sendMessageRequestResponse", {
            "recipient": [sender],
            "type": "accept" if accept else "delete",
        })

    # ── Polls ─────────────────────────────────────────────────────────────────

    async def create_poll(
        self,
        question: str,
        options: list[str],
        recipient: str | None = None,
        group_id: str | None = None,
        multi_select: bool = False,
    ) -> SendResult:
        """Create a poll and send it to a contact or group."""
        _one_conversation(recipient, group_id)
        check_poll(question, options)
        await self._rate_limiter.acquire()
        # signal-cli's real CLI/RPC keys are "question"/"option"/"no-multi" (multi-select
        # is ON by default, disabled via no-multi) — not "poll-question"/"poll-options"/
        # "poll-multi-select", which don't exist and were silently dropped/ignored.
        params: dict = {
            "question": question,
            "option": options,
        }
        if not multi_select:
            params["no-multi"] = True
        if group_id:
            params["groupId"] = group_id
        else:
            params["recipient"] = [recipient]
        ts, confirmed = _sent_timestamp(await self._rpc("sendPollCreate", params))
        return SendResult(timestamp=ts, recipient=group_id or recipient or "", success=True,
                          confirmed=confirmed)

    async def vote_poll(
        self,
        target_author: str,
        target_timestamp: int,
        votes: list[int],
        recipient: str | None = None,
        group_id: str | None = None,
    ) -> None:
        """Vote on an existing poll (identified by its author + message timestamp).

        signal-cli requires an incrementing vote-count per poll to allow re-votes;
        that's tracked locally and applied automatically.
        """
        _one_conversation(recipient, group_id)
        vote_count = await asyncio.to_thread(
            _store.get_and_increment_vote_count, target_author, target_timestamp
        )
        params: dict = {
            "poll-author": target_author,
            "poll-timestamp": target_timestamp,
            "option": votes,
            "vote-count": vote_count,
        }
        if group_id:
            params["groupId"] = group_id
        else:
            params["recipient"] = [recipient]
        await self._rpc("sendPollVote", params)

    async def terminate_poll(
        self,
        target_author: str,
        target_timestamp: int,
        recipient: str | None = None,
        group_id: str | None = None,
    ) -> None:
        """Terminate (end) a poll you created (identified by its message timestamp).

        target_author is accepted for API symmetry with vote_poll but signal-cli's
        sendPollTerminate only needs poll-timestamp — you can only terminate your own polls.
        """
        _one_conversation(recipient, group_id)
        params: dict = {
            "poll-timestamp": target_timestamp,
        }
        if group_id:
            params["groupId"] = group_id
        else:
            params["recipient"] = [recipient]
        await self._rpc("sendPollTerminate", params)

    # ── Identity / safety numbers ─────────────────────────────────────────────

    async def list_identities(self, number: str | None = None) -> list[dict]:
        # ListIdentitiesCommand reads "number" (-n/--number), not "recipient".
        params = {"number": number} if number else {}
        result = await self._rpc("listIdentities", params or None)
        return result if isinstance(result, list) else [result] if result else []

    async def trust_identity(self, number: str, trust_all_known: bool = False, safety_number: str | None = None) -> None:
        params: dict = {"recipient": number}
        if safety_number:
            params["verifiedSafetyNumber"] = safety_number
        else:
            params["trustAllKnownKeys"] = trust_all_known
        await self._rpc("trust", params)

    # ── Account / number change ───────────────────────────────────────────────

    async def start_change_number(
        self, number: str, voice: bool = False, captcha: str | None = None
    ) -> None:
        """Initiate a phone number change. Signal will send a verification code."""
        params: dict = {"number": number}
        if voice:
            params["voice"] = True
        if captcha:
            params["captcha"] = captcha
        await self._rpc("startChangeNumber", params)

    async def finish_change_number(
        self, number: str, verification_code: str, pin: str | None = None
    ) -> None:
        """Complete a phone number change using the verification code."""
        params: dict = {"number": number, "verificationCode": verification_code}
        if pin:
            params["pin"] = pin
        await self._rpc("finishChangeNumber", params)

    async def submit_rate_limit_challenge(self, challenge: str, captcha: str) -> None:
        """Submit a rate-limit challenge token + solved captcha to unblock the account."""
        await self._rpc("submitRateLimitChallenge", {
            "challenge": challenge,
            "captcha": captcha,
        })

    # ── Scheduled messages ────────────────────────────────────────────────────

    async def _mark_unmarked_sent(self) -> bool:
        """Write down the scheduled jobs that went out but are not yet marked sent. True once none is left.

        A job that went out is never marked failed and never sent again; if the record cannot be written it
        stays claimed ("sending"), and this process keeps it away from the stale-claim sweep."""
        for job_id in sorted(self._sent_unmarked):
            for attempt in range(3):
                try:
                    await asyncio.to_thread(_store.mark_scheduled_sent, job_id)
                except Exception as e:
                    if attempt == 2:
                        logger.error("scheduled message %s was sent but could not be marked sent: %s", job_id, e)
                    else:
                        await asyncio.sleep(0.05)
                else:
                    self._sent_unmarked.discard(job_id)
                    break
        return not self._sent_unmarked

    async def settle_scheduled_claims(self) -> list[dict]:
        """Write down scheduled jobs that went out but are not yet marked sent, then fail the claims of
        dead senders. The sweep skips the jobs this process knows were sent. Returns the swept jobs.

        Every path that sweeps (the run, the watch service) goes through here, even when nothing is due."""
        await self._mark_unmarked_sent()
        return await asyncio.to_thread(_store.fail_stale_scheduled_claims, self._sent_unmarked)

    async def process_scheduled_messages(self, ids: list[int] | None = None) -> list[dict]:
        """Send any scheduled messages that are due now. Returns list of results.

        ids: send only these among the due pending jobs (an empty list sends nothing).
        Each job is claimed before sending, so concurrent runs never send it twice. A job
        left claimed by a process that died is reported as failed and never resent.
        No daemon is started here: while none is reachable, due jobs are reported as "pending".
        """
        from datetime import datetime as _dt
        from . import store as _store

        stale = await self.settle_scheduled_claims()
        due = await asyncio.to_thread(_store.get_pending_scheduled, now=_dt.now())
        results = []
        if ids is None:
            results = [{"id": j["id"], "status": "failed", "error": j["error"]} for j in stale]
        else:
            wanted = set(ids)
            due = [job for job in due if job["id"] in wanted]
        # asked before claiming, so a job is only ever claimed when it can go out
        reachable = not due or await self._daemon_alive()
        for job in due:
            if not reachable:
                results.append({"id": job["id"], "status": "pending", "error": _STILL_PENDING})
                continue
            try:
                if not await asyncio.to_thread(_store.claim_scheduled_message, job["id"]):
                    continue  # another process took it, or it was cancelled meanwhile
            except Exception as claim_error:  # nothing was sent for this job; keep the results so far
                logger.error("scheduled message %s could not be claimed: %s", job["id"], claim_error)
                results.append({"id": job["id"], "status": "failed", "error": (
                    f"Could not be started ({claim_error}); it was not sent and is still pending.")})
                continue
            try:
                if job["group_id"] and job["recipient"]:  # rows from before this was refused
                    raise SignalError("Scheduled with both recipient and group_id; give one, not both. "
                                      "Nothing was sent.")
                with _no_daemon_start():
                    if job["group_id"]:
                        result = await self.send_group_message(job["group_id"], job["message"])
                    else:
                        result = await self.send_message(job["recipient"], job["message"])
            except DaemonUnreachableError:  # it never left: the job can safely be tried again
                reachable = False
                try:
                    await asyncio.to_thread(_store.release_scheduled_claim, job["id"])
                except Exception as release_error:  # stays claimed; the stale-claim sweep reports it
                    logger.error("scheduled message %s could not be released: %s", job["id"], release_error)
                results.append({"id": job["id"], "status": "pending", "error": _STILL_PENDING})
                continue
            except Exception as e:
                try:
                    await asyncio.to_thread(_store.mark_scheduled_failed, job["id"], str(e))
                except Exception as mark_error:  # the next run's stale-claim sweep will report it
                    logger.error("scheduled message %s failed (%s) and could not be marked failed: %s",
                                 job["id"], e, mark_error)
                results.append({"id": job["id"], "status": "failed", "error": str(e)})
                continue
            entry = {"id": job["id"], "status": "sent"} | (
                {"timestamp": result.timestamp} if result.confirmed else {"delivery_confirmed": False})
            self._sent_unmarked.add(job["id"])  # until the record is written, the sweep must not fail it
            await self._mark_unmarked_sent()
            if job["id"] in self._sent_unmarked:
                entry["warning"] = ("Sent, but the job could not be marked as sent in the local store; "
                                    "it will not be sent again.")
            results.append(entry)
        return results

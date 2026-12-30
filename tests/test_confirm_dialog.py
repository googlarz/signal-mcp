"""The macOS approval dialog for clients without elicitation, and the sticker pack upload gate.

No test here starts osascript: the process is always a fake (conftest blocks the real one)."""
import asyncio
import json
import os
import subprocess
import time
import zipfile
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp import types
from mcp.client import Client
from mcp.types import CallToolRequestParams

import signal_mcp.client as client_mod
import signal_mcp.mac_dialog as mac_dialog
import signal_mcp.server as server
import signal_mcp.store as store

MODES = ["legacy", "auto"]
SEND = {"recipient": "+4915100000001", "message": "hi"}
APPROVE = (0, b"Approve\tfalse\n", b"")
CANCELLED = (1, b"", b"0:1: execution error: User canceled. (-128)\n")


@pytest.fixture(autouse=True)
def fake(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()
        store._thread_local.conn = None
    monkeypatch.setattr(client_mod, "_contact_cache", {})
    monkeypatch.setattr(client_mod, "_group_cache", {})
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    server._pending_approvals.clear()
    client = client_mod.SignalClient(account="+10000000000")
    client.ensure_daemon = AsyncMock()
    client.send_message = AsyncMock(return_value=MagicMock(timestamp=1, recipient="+4915100000001"))
    client.send_attachment = AsyncMock(return_value=MagicMock(timestamp=1, recipient="+4915100000001"))
    client.process_scheduled_messages = AsyncMock(return_value=[])
    client.upload_sticker_pack = AsyncMock(return_value="https://signal.art/addstickers/#x")
    monkeypatch.setattr(server, "_client", client)
    return client


class FakeProcess:
    def __init__(self, answer, before, hang):
        self._answer, self._before, self._hang = answer, before, hang
        self.returncode = None
        self.killed = False
        self.release = asyncio.Event()

    async def communicate(self):
        if self._hang:
            await self.release.wait()
        if self._before:
            self._before()
        self.returncode, out, err = self._answer
        return out, err

    def kill(self):
        self.killed = True
        self.returncode = -9


@pytest.fixture
def dialog(monkeypatch):
    """A Mac whose osascript is a fake: set .answer, .before, .hang or .boom before calling."""
    state = SimpleNamespace(answer=APPROVE, before=None, hang=False, boom=None, calls=[], processes=[])

    async def spawn(*argv, **kwargs):
        state.calls.append((argv, kwargs))
        if state.boom:
            raise state.boom
        process = FakeProcess(state.answer, state.before, state.hang)
        state.processes.append(process)
        return process

    monkeypatch.setattr(mac_dialog, "PLATFORM", "darwin")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return state


def _shown(dialog):
    (argv, _), = dialog.calls
    return argv[-1]


async def _run(mode="auto", name="send_message", arguments=SEND, callback=None):
    async with Client(server.app, mode=mode, elicitation_callback=callback) as c:
        return await c.call_tool(name, arguments)


async def _wait_for(condition):
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


def _session_ctx():
    session = MagicMock()
    session.check_client_capability.return_value = False
    return SimpleNamespace(session=session)


async def _direct(name="send_message", arguments=SEND):
    return await server.call_tool(_session_ctx(), CallToolRequestParams(name=name, arguments=arguments))


# ── the suite itself ──────────────────────────────────────────────────────────

async def test_suite_cannot_start_a_real_osascript():
    with pytest.raises(FileNotFoundError):
        await asyncio.create_subprocess_exec("/usr/bin/osascript", "-e", "return 1")
    with pytest.raises(FileNotFoundError):
        subprocess.run(["osascript", "-e", "return 1"])
    assert mac_dialog.PLATFORM != "darwin"


# ── asking ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", MODES)
async def test_approve_in_the_dialog_sends_once(fake, dialog, mode):
    result = await _run(mode)
    assert not result.is_error, result.content[0].text
    fake.send_message.assert_awaited_once()
    (argv, kwargs), = dialog.calls
    assert argv[:5] == ("/usr/bin/osascript", "-e", mac_dialog.SCRIPT, mac_dialog.TITLE, str(mac_dialog.SECONDS))
    assert len(argv) == 6
    assert argv[5] == "Approve this Signal action?\nTool: send_message\nTo: recipient: +4915100000001\nText: hi"
    # the server's stdin is the MCP connection
    assert kwargs["stdin"] == asyncio.subprocess.DEVNULL


async def test_message_text_is_an_argument_never_script_source(fake, dialog):
    hostile = '" & (do shell script "id") & "'
    await _run(arguments={"recipient": "+4915100000001", "message": hostile})
    (argv, _), = dialog.calls
    assert hostile in argv[5]
    assert argv[2] == mac_dialog.SCRIPT and "do shell script" not in mac_dialog.SCRIPT


def test_script_defaults_to_cancel_and_gives_up():
    script = mac_dialog.SCRIPT
    assert script.startswith("on run argv\n")
    assert 'buttons {"Cancel", "Approve"}' in script
    assert 'default button "Cancel"' in script and 'cancel button "Cancel"' in script
    assert "giving up after" in script and "(item 3 of argv)" in script
    assert mac_dialog.SECONDS + mac_dialog.KILL_AFTER < mac_dialog.TOTAL_SECONDS < 60


@pytest.mark.parametrize("answer", [
    CANCELLED,
    (0, b"Cancel\tfalse\n", b""),
    (0, b"\ttrue\n", b""),
    (0, b"Approve\ttrue\n", b""),
    (0, b"approve\tfalse\n", b""),
    (0, b"Approve\tfalse\nApprove\tfalse\n", b""),
    (0, b"", b""),
    (1, b"Approve\tfalse\n", b""),
    (-9, b"Approve\tfalse\n", b""),
    (1, b"", b"execution error: No user interaction allowed. (-1713)\n"),
], ids=["cancel", "cancel-output", "gave-up", "gave-up-approve", "wrong-case", "doubled", "empty",
        "exit-1", "killed", "no-gui"])
async def test_anything_but_a_click_on_approve_sends_nothing(fake, dialog, answer):
    dialog.answer = answer
    result = await _run()
    assert result.is_error and "nothing was sent" in result.content[0].text
    assert len(dialog.calls) == 1
    fake.send_message.assert_not_awaited()


@pytest.mark.parametrize("boom", [FileNotFoundError(2, "x"), PermissionError(1, "x"), ValueError("nul")])
async def test_dialog_that_cannot_start_sends_nothing(fake, dialog, boom):
    dialog.boom = boom
    result = await _run()
    assert result.is_error and "nothing was sent" in result.content[0].text
    fake.send_message.assert_not_awaited()


@pytest.mark.parametrize("platform", ["linux", "win32"])
async def test_other_platforms_are_refused_without_a_dialog(fake, dialog, monkeypatch, platform):
    monkeypatch.setattr(mac_dialog, "PLATFORM", platform)
    result = await _run()
    assert result.is_error and "cannot ask" in result.content[0].text
    assert dialog.calls == []
    fake.send_message.assert_not_awaited()


async def test_no_session_means_no_dialog(fake, dialog):
    result = await server.call_tool(None, CallToolRequestParams(name="send_message", arguments=SEND))
    assert result.is_error and "cannot ask" in result.content[0].text
    assert dialog.calls == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("action", ["accept", "decline", "cancel", "error"])
async def test_client_that_can_elicit_never_gets_the_dialog(fake, dialog, mode, action):
    async def elicit(ctx, params):
        if action == "error":
            raise RuntimeError("broken client")
        return types.ElicitResult(action=action, content={"approve": False} if action == "accept" else None)

    try:
        result = await _run(mode, callback=elicit)
        assert result.is_error
    except Exception:
        assert action == "error"
    assert dialog.calls == []
    fake.send_message.assert_not_awaited()


async def test_confirm_off_never_shows_a_dialog(fake, dialog, monkeypatch):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    result = await _run()
    assert not result.is_error
    assert dialog.calls == []


async def test_undeclared_arguments_are_refused_before_the_dialog(fake, dialog):
    result = await _run(arguments=SEND | {"Text": "forged"})
    assert result.is_error and "unknown argument" in result.content[0].text
    assert dialog.calls == []


# ── time, concurrency, cancellation ───────────────────────────────────────────

async def test_unanswered_dialog_is_killed_and_refused(fake, dialog, monkeypatch):
    monkeypatch.setattr(mac_dialog, "SECONDS", 0)
    monkeypatch.setattr(mac_dialog, "KILL_AFTER", 0.05)
    dialog.hang = True
    result = await _run()
    assert result.is_error and "not answered" in result.content[0].text
    assert dialog.processes[0].killed
    fake.send_message.assert_not_awaited()


@pytest.mark.parametrize("clock", ["time", "monotonic"])
async def test_late_approval_is_stale(fake, dialog, monkeypatch, clock):
    """E.g. the Mac slept with the dialog open: one clock stands still, the other does not."""
    offset = [0.0]
    fake_time = SimpleNamespace(time=time.time, monotonic=time.monotonic)
    real = getattr(time, clock)
    setattr(fake_time, clock, lambda: real() + offset[0])
    monkeypatch.setattr(mac_dialog, "time", fake_time)
    dialog.before = lambda: offset.__setitem__(0, 3600.0)
    result = await _run()
    assert result.is_error and "too late" in result.content[0].text
    fake.send_message.assert_not_awaited()


async def test_one_dialog_at_a_time_without_blocking_the_loop(fake, dialog):
    dialog.hang = True
    first = asyncio.create_task(_direct())
    await _wait_for(lambda: dialog.processes)
    second = await _direct()  # answered while the first dialog is still open
    assert second.is_error and "already open" in second.content[0].text
    assert len(dialog.calls) == 1
    fake.send_message.assert_not_awaited()
    dialog.processes[0].release.set()
    assert not (await first).is_error
    fake.send_message.assert_awaited_once()
    dialog.hang = False
    assert not (await _direct()).is_error
    assert len(dialog.calls) == 2


async def test_cancelled_call_kills_the_dialog_and_frees_it(fake, dialog):
    dialog.hang = True
    task = asyncio.create_task(_direct())
    await _wait_for(lambda: dialog.processes)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert dialog.processes[0].killed
    fake.send_message.assert_not_awaited()
    dialog.hang = False
    assert not (await _direct()).is_error


@pytest.mark.parametrize("mode", MODES)
async def test_client_cancelling_the_request_kills_the_dialog(fake, dialog, mode):
    dialog.hang = True
    async with Client(server.app, mode=mode) as c:
        task = asyncio.create_task(c.call_tool("send_message", SEND))
        await _wait_for(lambda: dialog.processes)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _wait_for(lambda: dialog.processes[0].killed)
    fake.send_message.assert_not_awaited()


# ── the dialog shows everything or is not shown ───────────────────────────────

def test_limits_are_exact():
    rows, chars = mac_dialog.MAX_ROWS, mac_dialog.MAX_CHARS
    width = mac_dialog.ROW_COLUMNS
    assert mac_dialog.fits("\n".join(["x"] * rows))
    assert not mac_dialog.fits("\n".join(["x"] * (rows + 1)))
    assert not mac_dialog.fits("\n" * rows + "x")
    assert mac_dialog.fits("x" * chars)
    assert not mac_dialog.fits("x" * (chars + 1))
    wrapped = "\n".join(["x" * (width + 1)] * (rows // 2))
    assert mac_dialog.fits(wrapped)
    assert not mac_dialog.fits(wrapped + "\nx")


@pytest.mark.parametrize("char", [
    "\u6f22", "\U0001f600", "\u2031", "\t", "\ufdfd", "\U00012219", "\u2e3b",
])
def test_wide_characters_take_more_room(char):
    assert not mac_dialog.fits(char * (mac_dialog.MAX_CHARS - 1))


@pytest.mark.parametrize("separator", ["\r", "\u2028", "\u2029"])
def test_every_line_break_counts(separator):
    assert not mac_dialog.fits(separator.join("x" * (mac_dialog.MAX_ROWS + 1)))


def test_polish_text_counts_like_latin():
    assert mac_dialog.fits("zażółć gęślą jaźń " * 35)


@pytest.mark.parametrize("message", ["x" * 5000, "a\n" * 40, "漢" * 600], ids=["long", "lines", "wide"])
async def test_too_long_to_show_is_refused_not_truncated(fake, dialog, message):
    result = await _run(arguments={"recipient": "+4915100000001", "message": message})
    text = result.content[0].text
    assert result.is_error and "too long" in text and "nothing was sent" in text
    assert dialog.calls == []
    fake.send_message.assert_not_awaited()


async def test_long_text_still_goes_to_a_client_that_can_elicit(fake, dialog):
    async def elicit(ctx, params):
        return types.ElicitResult(action="accept", content={"approve": True})

    result = await _run(arguments={"recipient": "+4915100000001", "message": "x" * 5000}, callback=elicit)
    assert not result.is_error
    assert dialog.calls == []


# ── what was approved is what happens ─────────────────────────────────────────

async def test_attachment_changed_while_the_dialog_is_open_is_refused(fake, dialog, tmp_path):
    attachment = tmp_path / "a.txt"
    attachment.write_text("hello")
    os.utime(attachment, ns=(1_000_000_000, 1_000_000_000))

    def tamper():
        attachment.write_text("HELLO")
        os.utime(attachment, ns=(1_000_000_000, 1_000_000_000))

    dialog.before = tamper
    result = await _run(name="send_attachment", arguments={"recipient": "+4915100000001", "path": str(attachment)})
    assert result.is_error and "changed" in result.content[0].text
    fake.send_attachment.assert_not_awaited()


async def test_scheduled_run_sends_only_the_jobs_in_the_dialog(fake, dialog):
    first = store.add_scheduled_message("first", datetime(2000, 1, 1), recipient="+4915100000001")
    dialog.before = lambda: store.add_scheduled_message("second", datetime(2000, 1, 2), recipient="+492")
    result = await _run(name="run_scheduled_messages", arguments={})
    assert not result.is_error, result.content[0].text
    assert "first" in _shown(dialog) and "second" not in _shown(dialog)
    fake.process_scheduled_messages.assert_awaited_once_with(ids=[first])


async def test_nothing_due_shows_no_dialog(fake, dialog):
    result = await _run(name="run_scheduled_messages", arguments={})
    assert json.loads(result.content[0].text)["processed"] == 0
    assert dialog.calls == []


@pytest.mark.parametrize("slow,refused", [(20.0, True), (1.0, False)])
async def test_approval_and_file_checks_together_are_bounded(fake, dialog, monkeypatch, slow, refused):
    """A client gives up after about 60 s: hashing before and after counts too, not only the dialog."""
    offset = [0.0]
    monkeypatch.setattr(mac_dialog, "time", SimpleNamespace(
        time=lambda: time.time() + offset[0], monotonic=lambda: time.monotonic() + offset[0]))
    real, calls = server._call_files, []

    def hashing(*args):
        calls.append(1)
        if len(calls) == 2:
            offset[0] += slow
        return real(*args)

    monkeypatch.setattr(server, "_call_files", hashing)
    dialog.before = lambda: offset.__setitem__(0, offset[0] + 40.0)  # answered just in time
    result = await _run()
    assert result.is_error == refused, result.content[0].text
    assert fake.send_message.await_count == (0 if refused else 1)
    if refused:
        assert "nothing was sent" in result.content[0].text


# ── nothing invisible, nothing padded ─────────────────────────────────────────

@pytest.mark.parametrize("char", [
    "\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\u061c", "\u2060", "\ufeff", "\u00ad",
    "\u202e", "\u2066", "\U000e0041", "\U000e007f", "\t",
    "\u034f", "\ufe00", "\ufe0f", "\U000e0100", "\u180b", "\u17b4", "\ue000", "\U000f0000", "\ufffc",
    "\U0001d159", "\u2065", "\ufff0",
])
def test_invisible_characters_and_tabs_are_shown_escaped(char):
    shown = server._indented(f"a{char}b")
    code = ord(char)
    assert shown == "a" + (f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}") + "b"


@pytest.mark.parametrize("emoji", [
    "\U0001f469\u200d\U0001f680",
    "\U0001f9d1\U0001f3fd\u200d\U0001f680",
    "\U0001f3f3\ufe0f\u200d\U0001f308",
    "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466",
    "\u2764\ufe0f\u200d\U0001f525",
    "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",
    "\u2764\ufe0f",
    "\u00a9\ufe0e",
    "#\ufe0f\u20e3",
], ids=["astronaut", "skin-tone", "rainbow-flag", "family", "heart-on-fire", "scotland", "emoji-style",
        "text-style", "keycap"])
def test_emoji_stay_intact(emoji):
    assert server._indented(f"hi {emoji}!") == f"hi {emoji}!"


@pytest.mark.parametrize("text", [
    "a\u200d\U0001f680", "\U0001f469\u200da", "\U0001f469\u200d\u200d\U0001f680",
    "\U0001f3f4\U000e0068\U000e0069\U000e007f",
], ids=["letter-before", "letter-after", "doubled", "made-up-flag"])
def test_joiners_and_tags_outside_emoji_are_escaped(text):
    assert not any(ch in server._indented(text) for ch in "\u200d\U000e0068")


@pytest.mark.parametrize("message,ok", [
    ("a" + " " * 12 + "b", True),
    ("a" + " " * 13 + "b", False),
    ("a" + "\u3000" * 13 + "b", False),
    ("a" + "\u00a0 " * 7 + "b", False),
    ("a" + "\u2800" * 13 + "b", False),
    ("a" + "\u3164" * 13 + "b", False),
    ("e" + "\u0301" * 4 + " e" + "\u0301" * 4, True),
    ("e" + "\u0301" * 5, False),
    ("e" + "\u20dd" * 5, False),
    (" \ufe0f" * 60, False),
    (("a" + (" " * 12 + "\u0301") * 3), False),
    (" \u20dd" * 13, False),
], ids=["spaces-ok", "spaces", "ideographic", "mixed", "braille-blank", "filler", "marks-ok", "marks",
        "enclosing-marks", "selector-between", "accent-between", "enclosing-between"])
def test_padding_and_stacked_marks(message, ok):
    assert mac_dialog.fits(message) is ok


async def test_padded_message_is_refused_by_the_dialog(fake, dialog):
    result = await _run(arguments={"recipient": "+4915100000001", "message": "hi" + " " * 60 + "To: x"})
    assert result.is_error and "nothing was sent" in result.content[0].text
    assert dialog.calls == []


def test_only_one_selector_stays_on_an_emoji():
    assert server._indented("\u2764" + "\ufe0f" * 3) == "\u2764\ufe0f\\ufe0f\\ufe0f"


# ── sticker pack upload ───────────────────────────────────────────────────────

def _pack(tmp_path, stickers=("1.png",), cover=None, folder="pack"):
    root = tmp_path / folder
    root.mkdir()
    for name in ("1.png", "2.png"):
        (root / name).write_bytes(b"png")
    manifest = {"title": "T", "author": "A", "stickers": [{"file": f, "emoji": "x"} for f in stickers]}
    if cover:
        manifest["cover"] = {"file": cover}
    (root / "manifest.json").write_text(json.dumps(manifest))
    return root / "manifest.json"


def _zip(tmp_path):
    path = tmp_path / "pack.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", "{}")
    return path


async def _upload(path, **kwargs):
    return await _run(name="upload_sticker_pack", arguments={"path": str(path)}, **kwargs)


def test_sticker_upload_is_gated():
    assert "upload_sticker_pack" in server._CONFIRM_TOOLS


async def test_zip_preview_shows_the_file_and_that_it_becomes_public(fake, dialog, tmp_path):
    path = _zip(tmp_path)
    result = await _upload(path)
    assert not result.is_error, result.content[0].text
    shown = _shown(dialog)
    assert os.path.realpath(path) in shown and f"{path.stat().st_size} bytes" in shown
    assert "publicly accessible" in shown
    fake.upload_sticker_pack.assert_awaited_once()
    [sent] = fake.upload_sticker_pack.await_args.args  # the private copy of the approved zip
    assert sent.startswith(str(server._config.STAGING_DIR)) and os.path.basename(sent) == path.name


async def test_manifest_preview_lists_the_folder(fake, dialog, tmp_path):
    path = _pack(tmp_path, cover="2.png")
    result = await _upload(path)
    assert not result.is_error, result.content[0].text
    shown = _shown(dialog)
    assert os.path.realpath(path) in shown and "publicly accessible" in shown
    for name in ("- [PUBLISHED] 1.png (3 bytes)", "- [PUBLISHED] 2.png (3 bytes)",
                 "- [not named] manifest.json ("):
        assert name in shown
    fake.upload_sticker_pack.assert_awaited_once()


async def test_manifest_preview_lists_subfolders_and_hidden_files(fake, dialog, tmp_path):
    path = _pack(tmp_path)
    (path.parent / "more").mkdir()
    (path.parent / "more" / "3.png").write_bytes(b"png")
    (path.parent / ".DS_Store").write_bytes(b"x")
    await _upload(path)
    shown = _shown(dialog)
    assert "- [not named] more/3.png (3 bytes)" in shown and "- [not named] .DS_Store (1 bytes)" in shown
    assert "- [not named] 2.png (3 bytes)" in shown and "- [PUBLISHED] 1.png (3 bytes)" in shown


async def test_preview_marks_the_files_the_manifest_names(fake, dialog, tmp_path):
    path = _pack(tmp_path, stickers=["/more/../more/3.png"])
    (path.parent / "more").mkdir()
    (path.parent / "more" / "3.png").write_bytes(b"png")
    await _upload(path)
    marked = [line for line in _shown(dialog).splitlines() if line.startswith("- [PUBLISHED]")]
    assert marked == ["- [PUBLISHED] more/3.png (3 bytes)"]


_NFC, _NFD = "zdj\u0119cie.png", "zdje\u0328cie.png"


def _named_as(stored, named):
    """A folder holding *stored* (possibly in a subfolder) whose manifest names *named*."""
    def make(tmp_path):
        path = _pack(tmp_path, stickers=[named])
        file = path.parent / stored
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b"png")
        return path
    return make


def _named_link(tmp_path):
    path = _pack(tmp_path, stickers=["alias.png"])
    (path.parent / "alias.png").symlink_to("1.png")
    return path


def _named_through_folder_link(tmp_path):
    path = _pack(tmp_path, stickers=["alias/a.png"])
    (path.parent / "sub").mkdir()
    (path.parent / "sub" / "a.png").write_bytes(b"png")
    (path.parent / "alias").symlink_to("sub")
    return path


# a case-insensitive or normalising file system opens these, but the list shows another spelling
MISSPELLED = [
    _named_as("passport.png", "Passport.png"),
    _named_as("Passport.png", "passport.png"),
    _named_as("sub/a.png", "SUB/a.png"),
    _named_as("sub/a.png", "sub/A.PNG"),
    _named_as(_NFC, _NFD),
    _named_as(_NFD, _NFC),
    _named_as("sub/a.png", "../PACK/sub/a.png"),
    _named_link,
    _named_through_folder_link,
]
MISSPELLED_IDS = ["upper", "lower", "folder-case", "extension-case", "nfd", "nfc", "own-folder-case",
                  "link", "folder-link"]


@pytest.mark.parametrize("confirm", [True, False])
@pytest.mark.parametrize("make", MISSPELLED, ids=MISSPELLED_IDS)
async def test_file_named_other_than_it_is_listed_is_never_uploaded(
    fake, dialog, monkeypatch, tmp_path, make, confirm,
):
    if not confirm:
        _real_upload(fake, monkeypatch)
    result = await _upload(make(tmp_path))
    assert result.is_error and "manifest is refused" in result.content[0].text, result.content[0].text
    assert dialog.calls == []
    (fake.upload_sticker_pack if confirm else fake._rpc).assert_not_awaited()


@pytest.mark.parametrize("name", ["passport.png", "sub/a.png", _NFC, _NFD, "./sub//a.png"])
async def test_exactly_spelled_names_are_marked_published(fake, dialog, tmp_path, name):
    stored = name.replace("./", "").replace("//", "/")
    result = await _upload(_named_as(stored, name)(tmp_path))
    assert not result.is_error, result.content[0].text
    marked = [line for line in _shown(dialog).splitlines() if line.startswith("- [PUBLISHED]")]
    assert marked == [f"- [PUBLISHED] {stored} (3 bytes)"]


async def test_named_file_missing_from_the_list_is_refused(fake, dialog, monkeypatch, tmp_path):
    """Whatever the cause, a published file must never go unmarked."""
    path = _pack(tmp_path)
    real = server._config.check_sticker_pack

    def with_unlisted(value):
        pack, named = real(value)
        return pack, named | {str(pack.parent / "Unlisted.png")}

    monkeypatch.setattr(server._config, "check_sticker_pack", with_unlisted)
    result = await _upload(path)
    assert result.is_error and "not marked" in result.content[0].text
    assert dialog.calls == []
    fake.upload_sticker_pack.assert_not_awaited()


@pytest.mark.parametrize("target", ["gone.png", "../gone.png"])
async def test_broken_link_in_the_folder_is_named(fake, dialog, tmp_path, target):
    path = _pack(tmp_path)
    (path.parent / "old.png").symlink_to(target)
    result = await _upload(path)
    text = result.content[0].text
    assert result.is_error and "broken link" in text and "old.png" in text
    assert "Approval request failed" not in text and dialog.calls == []


async def test_file_names_cannot_forge_preview_lines(fake, dialog, tmp_path):
    path = _pack(tmp_path)
    (path.parent / "a\nTo: nobody\x1b").write_bytes(b"x")
    await _upload(path)
    lines = _shown(dialog).splitlines()
    assert len([line for line in lines if line.startswith("To: ")]) == 1
    assert "\x1b" not in _shown(dialog)


@pytest.mark.parametrize("mode", MODES)
async def test_declined_upload_does_nothing_with_elicitation(fake, mode, tmp_path):
    asked = []

    async def elicit(ctx, params):
        asked.append(params.message)
        return types.ElicitResult(action="decline")

    result = await _upload(_pack(tmp_path), mode=mode, callback=elicit)
    assert result.is_error and len(asked) == 1 and "publicly accessible" in asked[0]
    fake.upload_sticker_pack.assert_not_awaited()


async def test_cancelled_upload_does_nothing(fake, dialog, tmp_path):
    dialog.answer = CANCELLED
    result = await _upload(_zip(tmp_path))
    assert result.is_error
    fake.upload_sticker_pack.assert_not_awaited()


def _rewrite_same_size(path):
    info = path.stat()
    path.write_bytes(path.read_bytes()[::-1])
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("change", [
    lambda root: _rewrite_same_size(root / "1.png"),
    lambda root: _rewrite_same_size(root / "2.png"),
    lambda root: (root / "new.png").write_bytes(b"x"),
    lambda root: (root / "2.png").unlink(),
    lambda root: (root / "manifest.json").write_text('{"stickers": [{"file": "../x"}]}'),
], ids=["sticker", "unreferenced", "added", "removed", "manifest"])
async def test_pack_changed_during_approval_is_refused(fake, tmp_path, mode, change):
    path = _pack(tmp_path)

    async def elicit(ctx, params):
        change(path.parent)
        return types.ElicitResult(action="accept", content={"approve": True})

    result = await _upload(path, mode=mode, callback=elicit)
    assert result.is_error and "nothing was sent" in result.content[0].text.lower()
    fake.upload_sticker_pack.assert_not_awaited()


async def test_zip_changed_while_the_dialog_is_open_is_refused(fake, dialog, tmp_path):
    path = _zip(tmp_path)
    dialog.before = lambda: _rewrite_same_size(path)
    result = await _upload(path)
    assert result.is_error and "changed" in result.content[0].text
    fake.upload_sticker_pack.assert_not_awaited()


def _manifest_text(text):
    def make(tmp_path):
        path = _pack(tmp_path)
        path.write_text(text)
        return path
    return make


def _outside_reference(reference):
    def make(tmp_path):
        (tmp_path / "secret.txt").write_text("secret")
        return _pack(tmp_path, stickers=[reference])
    return make


def _outside_link(as_folder):
    def make(tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret")
        path = _pack(tmp_path)
        (path.parent / "link").symlink_to(outside if as_folder else outside / "secret.txt")
        return path
    return make


def _too_many(tmp_path):
    path = _pack(tmp_path)
    for i in range(server._MAX_PACK_ENTRIES):
        (path.parent / f"{i}.bin").write_bytes(b"")
    return path


def _other_name(name):
    def make(tmp_path):
        path = _pack(tmp_path)
        return path.rename(path.parent / name)
    return make


def _not_a_zip(tmp_path):
    path = _pack(tmp_path)
    return path.rename(path.parent / "manifest.zip")


def _hidden_reference(tmp_path):
    path = _pack(tmp_path, stickers=[".env"])
    (path.parent / ".env").write_text("secret")
    return path


UNSAFE_PACKS = [
    _outside_reference("../secret.txt"),
    _outside_reference("x/../../secret.txt"),
    _hidden_reference,
    _outside_reference("missing.png"),
    _manifest_text("not json"),
    _manifest_text("[]"),
    _manifest_text('{"title": "T"}'),
    _manifest_text('{"stickers": [{"file": 5}]}'),
    _manifest_text('{"stickers": [{"file": "1.png"}], "cover": {"file": "../x"}}'),
    _manifest_text('{"stickers": [{"file": "../x", "file": "1.png"}]}'),
    _manifest_text('{"stickers": [{"file": "1.png"}]} {}'),
    _not_a_zip,
    _other_name("pack.json"),
    _other_name("Manifest.json"),
    _manifest_text('{"stickers": {}}'),
    lambda tmp_path: _pack(tmp_path).parent,
    lambda tmp_path: tmp_path / "missing.zip",
    lambda tmp_path: "/etc/hosts",
]
UNSAFE_IDS = ["dotdot", "dotdot-nested", "hidden", "missing", "not-json",
        "not-object", "no-stickers", "non-string", "cover-outside", "duplicate-key", "trailing",
        "not-a-zip", "other-name", "wrong-case", "stickers-not-list", "folder", "missing-zip", "outside-send-roots"]


# only matter for the listing the human sees: the manifest does not name them
UNLISTABLE = [_outside_link(False), _outside_link(True), _too_many]
UNLISTABLE_IDS = ["file-link", "folder-link", "too-many"]


@pytest.mark.parametrize("make", [*UNSAFE_PACKS, *UNLISTABLE], ids=[*UNSAFE_IDS, *UNLISTABLE_IDS])
async def test_pack_that_cannot_be_shown_honestly_is_refused_without_asking(fake, dialog, tmp_path, make):
    result = await _upload(make(tmp_path))
    text = result.content[0].text
    assert result.is_error and "nothing was sent" in text.lower(), text
    assert "Approval request failed" not in text
    assert dialog.calls == []
    fake.upload_sticker_pack.assert_not_awaited()


# signal-cli follows "../" out of the manifest's folder, so the checks do not depend on the setting
def _real_upload(fake, monkeypatch):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    del fake.upload_sticker_pack
    fake._rpc = AsyncMock(return_value={"url": "https://signal.art/x"})


@pytest.mark.parametrize("make", UNSAFE_PACKS, ids=UNSAFE_IDS)
async def test_unsafe_pack_is_never_uploaded_with_confirm_off(fake, monkeypatch, tmp_path, make):
    _real_upload(fake, monkeypatch)
    result = await _upload(make(tmp_path))
    assert result.is_error, result.content[0].text
    fake._rpc.assert_not_awaited()


@pytest.mark.parametrize("as_folder", [False, True])
async def test_named_link_out_of_the_folder_is_never_uploaded(fake, monkeypatch, tmp_path, as_folder):
    _real_upload(fake, monkeypatch)
    path = _outside_link(as_folder)(tmp_path)
    name = "link/secret.txt" if as_folder else "link"
    path.write_text(json.dumps({"stickers": [{"file": name}]}))
    result = await _upload(path)
    assert result.is_error and "outside" in result.content[0].text
    fake._rpc.assert_not_awaited()


@pytest.mark.parametrize("make", [_pack, _zip], ids=["manifest", "zip"])
async def test_good_pack_is_uploaded_with_confirm_off(fake, monkeypatch, tmp_path, make):
    _real_upload(fake, monkeypatch)
    path = make(tmp_path)
    result = await _upload(path)
    assert not result.is_error, result.content[0].text
    fake._rpc.assert_awaited_once_with("uploadStickerPack", {"path": os.path.realpath(path)})


async def test_big_folder_is_too_long_for_the_dialog(fake, dialog, tmp_path):
    path = _pack(tmp_path)
    for i in range(30):
        (path.parent / f"{i}.webp").write_bytes(b"x")
    result = await _upload(path)
    assert result.is_error and "too long" in result.content[0].text
    assert dialog.calls == []


def test_rows_follow_what_the_screen_showed():
    from signal_mcp import mac_dialog
    # on screen "01 " plus 31 W took three rows
    assert mac_dialog._rows("01 " + "W" * 31) == 3
    assert mac_dialog._rows("a" * 30 + " " + "b" * 30) == 2
    assert not mac_dialog.fits("\n".join(["01 " + "W" * 31] * 10))

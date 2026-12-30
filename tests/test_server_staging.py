"""What was approved is what gets sent: private copies of approved files, quoted text resolved once."""
import asyncio
import os
import stat
import time
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.types import CallToolRequestParams, InputRequiredResult

import signal_mcp.client as client_mod
import signal_mcp.config as config
import signal_mcp.server as server
import signal_mcp.store as store
from signal_mcp.models import Message

THEM = "+4915100000001"
TS = 1_700_000_000_000
FILE_KEYS = ("attachment", "previewImage", "avatar", "quoteAttachment")


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(store, "_initialized_paths", set())
    if getattr(store._thread_local, "conn", None) is not None:
        store._thread_local.conn.close()
        store._thread_local.conn = None
    monkeypatch.setattr(client_mod, "_contact_cache", {})
    monkeypatch.setattr(client_mod, "_group_cache", {})
    (tmp_path / "allowed").mkdir()
    (tmp_path / "private").mkdir()
    monkeypatch.setattr(config, "SEND_ROOTS", [tmp_path / "allowed"])
    monkeypatch.setattr(server, "_CONFIRM_SENDS", True)
    server._pending_approvals.clear()


@pytest.fixture
def files(tmp_path):
    def make(name="a.txt", data=b"approved bytes", where="allowed"):
        path = tmp_path / where / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)
    return make


def _uploads(params: dict) -> list[str]:
    """Every local file path the request names, as signal-cli would read it."""
    found = []
    for key in FILE_KEYS:
        value = params.get(key)
        for item in value if isinstance(value, list) else [value] if value else []:
            if key == "quoteAttachment":  # contentType[:filename[:previewFile]]
                found += item.split(":", 2)[2:]
            else:
                found.append(item)
    return found


@pytest.fixture
def client(monkeypatch):
    fake = client_mod.SignalClient(account="+10000000000")
    fake.ensure_daemon = AsyncMock()
    fake.sent = []  # (method, params, [(path, bytes, file mode, folder mode)])

    async def rpc(method, params=None):
        seen = []
        for path in _uploads(params or {}):
            assert Path(path).is_file(), f"not a regular file: {path}"  # reading a pipe would hang
            seen.append((path, Path(path).read_bytes(), stat.S_IMODE(os.stat(path).st_mode),
                         stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode)))
        fake.sent.append((method, params, seen))
        return {"timestamp": TS, "groupId": "g2"}

    fake._rpc = rpc
    monkeypatch.setattr(server, "_client", fake)
    return fake


def _ctx(approve=True, before=None, can_send_request=True):
    session = MagicMock()
    session.check_client_capability.return_value = True
    session.can_send_request = can_send_request

    async def elicit(*args):
        if before:
            before()
        return SimpleNamespace(action="accept", content={"approve": approve})

    session.elicit_form = AsyncMock(side_effect=elicit)
    return SimpleNamespace(session=session)


async def _call(ctx, name, arguments, **extra):
    return await server.call_tool(ctx, CallToolRequestParams(name=name, arguments=arguments, **extra))


def _staged_left() -> list[Path]:
    return list(config.STAGING_DIR.iterdir()) if config.STAGING_DIR.exists() else []


def _calls(files):
    """One call for every way a tool takes a local file."""
    quote = {"quote_author": THEM, "quote_timestamp": TS}
    return {
        "send_attachment path": lambda: ("send_attachment", {"recipient": THEM, "path": files()}),
        "send_attachment paths": lambda: ("send_attachment", {"recipient": THEM, "paths": [files()]}),
        "send_group_attachment": lambda: ("send_group_attachment", {"group_id": "g1", "path": files()}),
        "send_note_to_self": lambda: ("send_note_to_self", {"message": "m", "attachments": [files()]}),
        "send_story": lambda: ("send_story", {"path": files("a.jpg")}),
        "preview_image": lambda: ("send_message", {
            "recipient": THEM, "message": "https://x.test", "preview_url": "https://x.test",
            "preview_title": "t", "preview_image": files("p.jpg")}),
        "quote preview": lambda: ("send_message", {
            "recipient": THEM, "message": "m", **quote,
            "quote_attachments": [f"image/jpeg:q.jpg:{files('q.jpg')}"]}),
        "create_group": lambda: ("create_group", {"name": "n", "members": [THEM], "avatar": files("av.png")}),
        "update_group": lambda: ("update_group", {"group_id": "g1", "avatar": files("av.png")}),
        "update_profile": lambda: ("update_profile", {"avatar_path": files("av.png")}),
    }


CASES = sorted(_calls(None))


@pytest.mark.parametrize("case", CASES)
async def test_the_approved_bytes_are_sent_even_if_the_original_changes_later(client, files, case):
    name, arguments = _calls(files)[case]()
    originals = [p for p in Path(config.SEND_ROOTS[0]).iterdir()]
    # runs after the approval is checked, before the request goes out
    client.ensure_daemon = AsyncMock(side_effect=lambda: [p.write_bytes(b"swapped") for p in originals])
    out = await _call(_ctx(), name, arguments)
    assert not out.is_error, out.content[0].text
    [(path, data, mode, folder_mode)] = [seen for _, _, found in client.sent for seen in found]
    assert data == b"approved bytes"
    assert Path(path).is_relative_to(config.STAGING_DIR) and Path(path).name == originals[0].name
    assert mode == 0o400 and folder_mode == 0o700
    assert not _staged_left()
    assert str(config.STAGING_DIR) not in out.content[0].text


async def test_the_retry_style_approval_stages_too(client, files):
    ctx = _ctx(can_send_request=False)
    arguments = {"recipient": THEM, "path": files()}
    first = await _call(ctx, "send_attachment", arguments)
    assert isinstance(first, InputRequiredResult) and not _staged_left()
    answer = {"approve": {"action": "accept", "content": {"approve": True}}}
    client.ensure_daemon = AsyncMock(side_effect=lambda: Path(arguments["path"]).write_bytes(b"swapped"))
    out = await _call(ctx, "send_attachment", arguments,
                      request_state=first.request_state, input_responses=answer)
    assert not out.is_error, out.content[0].text
    assert client.sent[0][2][0][1] == b"approved bytes"
    assert not _staged_left()


async def test_a_change_between_the_check_and_the_copy_is_refused(monkeypatch, client, files):
    path = files()
    real = config.ensure_staging_dir

    def swap():
        Path(path).write_bytes(b"swapped")
        return real()

    monkeypatch.setattr(config, "ensure_staging_dir", swap)
    out = await _call(_ctx(), "send_attachment", {"recipient": THEM, "path": path})
    assert out.is_error and "changed after you were asked" in out.content[0].text
    assert client.sent == [] and not _staged_left()


async def test_one_file_named_twice_is_sent_once_and_equal_names_stay_apart(client, files):
    one, two = files("same.txt", b"one"), files("sub/same.txt", b"two")
    out = await _call(_ctx(), "send_attachment", {"recipient": THEM, "path": one, "paths": [one, two]})
    assert not out.is_error, out.content[0].text
    assert [data for _, data, _, _ in client.sent[0][2]] == [b"one", b"two"]
    assert not _staged_left()


async def test_a_colon_in_a_file_name_survives_the_quote_spec(client, files):
    arguments = {"recipient": THEM, "message": "m", "quote_author": THEM, "quote_timestamp": TS,
                 "quote_attachments": [f"image/jpeg:q.jpg:{files('a:b.jpg')}", "text/plain"]}
    out = await _call(_ctx(), "send_message", arguments)
    assert not out.is_error, out.content[0].text
    specs = client.sent[0][1]["quoteAttachment"]
    assert specs[0].startswith("image/jpeg:q.jpg:") and specs[0].endswith("/a:b.jpg") and specs[1] == "text/plain"


@pytest.mark.parametrize("where,name", [("private", "k.png"), ("allowed", ".secret.png")])
@pytest.mark.parametrize("tool,arguments", [
    ("create_group", {"name": "n", "members": [THEM]}),  # its avatar is not checked before the question
    ("update_group", {"group_id": "g1"}),
    ("update_profile", {}),
    ("send_note_to_self", {"message": "m"}),
])
async def test_staging_never_widens_what_may_be_sent(client, files, tmp_path, where, name, tool, arguments):
    forbidden = files(name, b"secret", where)
    link = tmp_path / "allowed" / "innocent.png"
    link.symlink_to(forbidden)
    key = {"create_group": "avatar", "update_group": "avatar", "update_profile": "avatar_path",
           "send_note_to_self": "attachments"}[tool]
    for path in (forbidden, str(link)):
        value = [path] if key == "attachments" else path
        out = await _call(_ctx(), tool, arguments | {key: value})
        assert out.is_error, out.content[0].text
    assert client.sent == [] and not _staged_left()


async def test_a_failed_send_leaves_no_copy(client, files):
    async def fail(method, params=None):
        assert Path(params["attachment"][0]).is_file()
        raise client_mod.SignalError("no network")

    client._rpc = fail
    out = await _call(_ctx(), "send_attachment", {"recipient": THEM, "path": files()})
    assert out.is_error and "no network" in out.content[0].text
    assert not _staged_left()


async def test_a_missing_or_special_file_is_refused(client, tmp_path):
    fifo = tmp_path / "allowed" / "pipe"
    os.mkfifo(fifo)
    for path in (str(tmp_path / "allowed" / "gone.png"), str(fifo), str(tmp_path / "allowed")):
        out = await asyncio.wait_for(_call(_ctx(), "update_profile", {"avatar_path": path}), 5)
        assert out.is_error, out.content[0].text
    assert client.sent == [] and not _staged_left()


async def test_without_approval_the_original_is_used(monkeypatch, client, files):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    path = files()
    out = await _call(None, "send_attachment", {"recipient": THEM, "path": path})
    assert not out.is_error
    assert client.sent[0][1]["attachment"] == [os.path.realpath(path)]
    assert not config.STAGING_DIR.exists()


async def test_a_declined_call_copies_nothing(client, files):
    out = await _call(_ctx(approve=False), "send_attachment", {"recipient": THEM, "path": files()})
    assert out.is_error and not config.STAGING_DIR.exists()


def test_old_leftovers_are_swept_and_fresh_ones_kept(tmp_path):
    root = config.ensure_staging_dir()
    for name in ("old", "fresh"):
        (root / name).mkdir()
        (root / name / "f.txt").write_bytes(b"x")
        (root / name / "f.txt").chmod(0o400)
    past = time.time() - 3700
    os.utime(root / "old", (past, past))
    outside = tmp_path / "allowed" / "keep.txt"
    outside.write_bytes(b"keep")
    (root / "link").symlink_to(outside.parent)
    os.utime(root / "link", (past, past), follow_symlinks=False)
    server._sweep_staging()
    assert sorted(p.name for p in root.iterdir()) == ["fresh"]
    assert outside.read_bytes() == b"keep"


def test_sweeping_without_a_staging_folder_does_nothing():
    server._sweep_staging()
    assert not config.STAGING_DIR.exists()


async def test_serve_sweeps_at_start(monkeypatch):
    class Reached(Exception):
        pass

    def stop():
        raise Reached

    monkeypatch.setattr(server, "_sweep_staging", stop)
    monkeypatch.setattr(server, "check_signal_cli_version", MagicMock(side_effect=AssertionError("too far")))
    with pytest.raises(Reached):
        await server.serve()


def _store_quoted(body):
    store.save_message(Message(id="q", sender=THEM, body=body, timestamp=datetime.fromtimestamp(TS / 1000)))


@pytest.mark.parametrize("tool,arguments", [
    ("send_message", {"recipient": THEM, "message": "m"}),
    ("send_group_message", {"group_id": "g1", "message": "m"}),
])
async def test_the_quoted_text_shown_is_the_text_sent(client, tool, arguments):
    _store_quoted("original words")
    ctx = _ctx(before=lambda: store.update_message_body(TS, "rewritten words", THEM))
    out = await _call(ctx, tool, arguments | {"quote_author": THEM, "quote_timestamp": TS})
    assert not out.is_error, out.content[0].text
    assert "Quoting: original words" in ctx.session.elicit_form.call_args.args[0]
    assert client.sent[0][1]["quoteMessage"] == "original words"


async def test_a_quote_unknown_when_asked_stays_empty(client):
    ctx = _ctx(before=lambda: _store_quoted("appeared later"))
    out = await _call(ctx, "send_message",
                      {"recipient": THEM, "message": "m", "quote_author": THEM, "quote_timestamp": TS})
    assert not out.is_error, out.content[0].text
    assert "Quoting: (empty)" in ctx.session.elicit_form.call_args.args[0]
    assert "quoteMessage" not in client.sent[0][1]


async def test_a_retry_approval_does_not_carry_over_to_other_quoted_text(client):
    _store_quoted("original words")
    ctx = _ctx(can_send_request=False)
    arguments = {"recipient": THEM, "message": "m", "quote_author": THEM, "quote_timestamp": TS}
    first = await _call(ctx, "send_message", arguments)
    store.update_message_body(TS, "rewritten words", THEM)
    answer = {"approve": {"action": "accept", "content": {"approve": True}}}
    second = await _call(ctx, "send_message", arguments,
                         request_state=first.request_state, input_responses=answer)
    assert isinstance(second, InputRequiredResult) and client.sent == []


@pytest.mark.parametrize("clock_moves", ["both", "wall only"])  # the second clock stops while the Mac sleeps
@pytest.mark.parametrize("age,sent", [(599, True), (601, False)])
async def test_an_approval_expires_after_ten_minutes(monkeypatch, client, clock_moves, age, sent):
    now = [1000.0, 50.0]
    monkeypatch.setattr(server._mac_dialog, "clock", lambda: (now[0], now[1]))
    ctx = _ctx(can_send_request=False)
    arguments = {"recipient": THEM, "message": "m"}
    first = await _call(ctx, "send_message", arguments)
    now[0] += age
    if clock_moves == "both":
        now[1] += age
    answer = {"approve": {"action": "accept", "content": {"approve": True}}}
    out = await _call(ctx, "send_message", arguments,
                      request_state=first.request_state, input_responses=answer)
    assert bool(client.sent) is sent
    if sent:
        return
    assert isinstance(out, InputRequiredResult) and out.request_state != first.request_state
    again = await _call(ctx, "send_message", arguments,
                        request_state=first.request_state, input_responses=answer)
    assert isinstance(again, InputRequiredResult) and not client.sent  # the old state is gone
    done = await _call(ctx, "send_message", arguments,
                       request_state=out.request_state, input_responses=answer)
    assert not done.is_error and len(client.sent) == 1


async def test_a_late_no_is_still_a_no(monkeypatch, client):
    now = [1000.0]
    monkeypatch.setattr(server._mac_dialog, "clock", lambda: (now[0], now[0]))
    ctx = _ctx(can_send_request=False)
    arguments = {"recipient": THEM, "message": "m"}
    first = await _call(ctx, "send_message", arguments)
    now[0] += 3600
    out = await _call(ctx, "send_message", arguments, request_state=first.request_state,
                      input_responses={"approve": {"action": "decline"}})
    assert out.is_error and "did not approve" in out.content[0].text and not client.sent


def _pack(tmp_path) -> tuple[Path, Path]:
    folder = tmp_path / "allowed" / "pack"
    folder.mkdir()
    (folder / "1.png").write_bytes(b"approved sticker")
    manifest = folder / "manifest.json"
    manifest.write_text('{"title": "t", "author": "a", "stickers": [{"file": "1.png"}]}')
    return folder, manifest


def _zip(tmp_path) -> Path:
    path = tmp_path / "allowed" / "pack.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", "{}")
    return path


async def test_a_zip_pack_is_sent_from_a_copy_like_any_file(client, tmp_path):
    path = _zip(tmp_path)
    approved = path.read_bytes()
    client.ensure_daemon = AsyncMock(side_effect=lambda: path.write_bytes(b"swapped"))
    uploaded = []

    async def rpc(method, params=None):
        uploaded.append((method, params["path"], Path(params["path"]).read_bytes()))
        return {"url": "https://signal.art/x"}

    client._rpc = rpc
    out = await _call(_ctx(), "upload_sticker_pack", {"path": str(path)})
    assert not out.is_error, out.content[0].text
    [(method, sent, data)] = uploaded
    assert data == approved and Path(sent).is_relative_to(config.STAGING_DIR) and sent.endswith("/pack.zip")
    assert not _staged_left()


@pytest.mark.parametrize("change", [
    lambda folder: (folder / "1.png").write_bytes(b"something else"),
    lambda folder: (folder / "manifest.json").write_text(
        '{"title": "secret", "author": "a", "stickers": [{"file": "1.png"}]}'),
    lambda folder: (folder / "extra.png").write_bytes(b"new"),
    lambda folder: (folder / "leak").symlink_to(folder.parent.parent / "private"),
    lambda folder: (folder / "1.png").unlink(),
], ids=["sticker", "manifest", "new file", "link outside", "removed"])
async def test_a_manifest_pack_changed_while_the_daemon_starts_is_not_uploaded(client, tmp_path, change):
    folder, manifest = _pack(tmp_path)
    client.ensure_daemon = AsyncMock(side_effect=lambda: change(folder))
    out = await _call(_ctx(), "upload_sticker_pack", {"path": str(manifest)})
    assert out.is_error and "nothing was sent or changed" in out.content[0].text.lower(), out.content[0].text
    assert client.sent == []


async def test_an_unchanged_manifest_pack_is_uploaded_from_its_folder(client, tmp_path):
    _, manifest = _pack(tmp_path)
    out = await _call(_ctx(), "upload_sticker_pack", {"path": str(manifest)})
    assert not out.is_error, out.content[0].text
    assert client.sent[0][1]["path"] == os.path.realpath(manifest)
    assert not config.STAGING_DIR.exists()
    client.ensure_daemon.assert_awaited_once()


async def test_without_approval_a_manifest_pack_is_not_compared(monkeypatch, client, tmp_path):
    monkeypatch.setattr(server, "_CONFIRM_SENDS", False)
    _, manifest = _pack(tmp_path)
    out = await _call(None, "upload_sticker_pack", {"path": str(manifest)})
    assert not out.is_error, out.content[0].text

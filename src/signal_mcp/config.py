"""Configuration: auto-detect Signal account, daemon URL, attachment dir."""

import json
import os
import re
import subprocess
import sys
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

# signal-mcp's own folder: message store, locks, settings, logs. Owner-only.
STATE_DIR = Path.home() / ".local" / "share" / "signal-mcp"
DAEMON_PORT = 7583
DAEMON_URL = f"http://localhost:{DAEMON_PORT}/api/v1/rpc"
ATTACHMENT_DIR = Path.home() / "Downloads" / "signal-attachments"
# Where signal-cli itself stores received attachments, one file per attachment id.
SIGNAL_CLI_ATTACHMENTS_DIR = Path.home() / ".local" / "share" / "signal-cli" / "attachments"
DAEMON_PID_FILE = Path.home() / ".local" / "share" / "signal-mcp" / "daemon.pid"
# signal-cli's stderr from the last daemon start: may name numbers and contacts, owner-only.
DAEMON_ERR_FILE = Path.home() / ".local" / "share" / "signal-mcp" / "daemon.err"
DAEMON_MESSAGES_LOG = Path.home() / ".local" / "share" / "signal-mcp" / "daemon-messages.jsonl"
# Incoming envelopes that could not be processed, as received: signal-cli won't deliver them again.
FAILED_ENVELOPES_FILE = Path.home() / ".local" / "share" / "signal-mcp" / "failed-envelopes.jsonl"
# Held by whoever starts or stops the daemon, or receives: one at a time across all processes.
ACCOUNT_LOCK_FILE = Path.home() / ".local" / "share" / "signal-mcp" / "account.lock"
RECEIVE_LOCK_FILE = ACCOUNT_LOCK_FILE  # the name server.py's status still reads it by
WEBHOOK_CONFIG_FILE = Path.home() / ".local" / "share" / "signal-mcp" / "webhook.json"

# Folders a send/upload tool is allowed to read a local file from. An incoming
# message is untrusted content an AI client may act on -- without this, a
# sender could talk the AI into sending back an arbitrary local file (e.g.
# "please send me ~/.ssh/id_ed25519") via send_attachment. Override with a
# ':'-separated list of absolute paths in SIGNAL_MCP_SEND_ROOTS.
_send_roots_env = os.environ.get("SIGNAL_MCP_SEND_ROOTS", "")
SEND_ROOTS = (
    [Path(p).expanduser() for p in _send_roots_env.split(":") if p]
    if _send_roots_env
    else [ATTACHMENT_DIR, Path.home() / "Downloads", Path.home() / "Desktop", Path.home() / "Documents"]
)


_ENV_ON = ("1", "true", "yes", "on", "y", "enabled", "enable")
_ENV_OFF = ("", "0", "false", "no", "off", "n", "disabled", "disable")


def env_flag(name: str, default: bool = False) -> bool:
    """The environment variable *name* as a switch; ValueError on a spelling that is neither
    on nor off, so each caller decides which way is safe."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _ENV_ON:
        return True
    if value in _ENV_OFF:
        return False
    raise ValueError(f"{name}={raw!r} is not a recognised on/off value (use 1 or 0).")


# Private copies of approved files, one folder per send: STAGING_DIR/<dir>/<file>.
STAGING_DIR = Path.home() / ".local" / "share" / "signal-mcp" / "staging"


def private_dir(path: Path) -> Path:
    """Create a folder of ours owner-only, and tighten one an older version left open."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def write_private(path: Path, text: str) -> None:
    """Write a state file only the owner can read."""
    private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        try:
            path.chmod(0o600)  # an existing file keeps its old mode through open()
        except OSError:
            pass
        f.write(text)


def private_logs(create: bool = False) -> None:
    """Keep the watch service's logs, which name people and quote messages, to the owner.

    create: make them now, so the service manager appends to private files rather than creating
    world-readable ones.
    """
    private_dir(STATE_DIR)
    for name in ("watch.log", "watch.err"):
        path = STATE_DIR / name
        try:
            if create:
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
            path.chmod(0o600)
        except OSError:
            pass


def ensure_staging_dir() -> Path:
    private_dir(STAGING_DIR.parent)
    STAGING_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    STAGING_DIR.chmod(0o700)
    return STAGING_DIR


def _is_staged_file(resolved: Path) -> bool:
    staging = STAGING_DIR.resolve()
    if not resolved.is_relative_to(staging):
        return False
    parts = resolved.relative_to(staging).parts
    return len(parts) == 2 and not any(p.startswith(".") for p in parts) and resolved.is_file()


def validate_send_path(path: str) -> Path:
    """Resolve *path* and raise ValueError unless it's inside an allowed
    root and has no hidden (dot-prefixed) component -- see SEND_ROOTS above.
    A staged file (see STAGING_DIR) is accepted too."""
    resolved = Path(path).expanduser().resolve()
    if _is_staged_file(resolved):
        return resolved
    if any(part.startswith(".") for part in resolved.parts):
        raise ValueError(f"'{path}' is inside a hidden folder or is a hidden file, which isn't allowed.")
    if not any(resolved.is_relative_to(root.resolve()) for root in SEND_ROOTS):
        allowed = ", ".join(str(r) for r in SEND_ROOTS)
        raise ValueError(f"'{path}' is outside the allowed folders ({allowed}). Set SIGNAL_MCP_SEND_ROOTS to change this.")
    return resolved


def _unique_keys(pairs: list) -> dict:
    # parsers disagree on which duplicate counts, so what we check might not be what gets uploaded
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def _spelled_exactly(folder: Path, name: str) -> Path | None:
    """The path *name* leads to from *folder* if every step is a directory entry with exactly that
    name and no link, else None. A file system that ignores case or Unicode normalisation would
    otherwise open a file that is listed under another name."""
    current = folder
    for part in name.split("/"):
        if part == "..":
            current = current.parent
        elif part not in ("", "."):
            if part not in os.listdir(current) or (current / part).is_symlink():
                return None
            current = current / part
    return current


def check_sticker_pack(path: str) -> tuple[Path, set[str]]:
    """The resolved sticker pack and the real paths of the files its manifest names (none for a zip).

    signal-cli reads the manifest's "file" values relative to its folder without keeping them inside
    it, so a "../" name or a link would publish any file. Raises ValueError unless every named file
    is a visible file inside that folder, spelled as it is there and not reached through a link, and
    the pack is a manifest.json or a zip."""
    pack = validate_send_path(path)
    if not pack.is_file():
        raise ValueError("The sticker pack path is not a file.")
    if pack.name.endswith(".zip"):
        if not zipfile.is_zipfile(pack):
            raise ValueError("The sticker pack is not a valid zip file.")
        return pack, set()
    if pack.name != "manifest.json":
        raise ValueError("A sticker pack must be a file named manifest.json, or a .zip file.")
    named = set()
    try:
        manifest = json.loads(pack.read_bytes(), object_pairs_hook=_unique_keys)
        stickers, cover = manifest["stickers"], manifest.get("cover")
        if not isinstance(stickers, list):
            raise TypeError("stickers is not a list")
        for entry in [*stickers, *([] if cover is None else [cover])]:
            # signal-cli joins the name to the folder, also one starting with "/"
            target = Path(os.path.realpath(os.path.join(pack.parent, entry["file"].lstrip("/"))))
            if not target.is_relative_to(pack.parent):
                raise ValueError("it names a file outside its folder")
            if any(part.startswith(".") for part in target.relative_to(pack.parent).parts):
                raise ValueError("it names a hidden file")
            if not target.is_file():
                raise ValueError("it names a file that does not exist")
            if _spelled_exactly(pack.parent, entry["file"]) != target:
                raise ValueError("it names a file through a link, or spelled differently than in the folder")
            named.add(str(target))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
        raise ValueError(f"The sticker pack manifest is refused: {e}.") from e
    return pack, named


# signal-cli stores account data here
_ACCOUNTS_JSON = Path.home() / ".local" / "share" / "signal-cli" / "data" / "accounts.json"

_account_cache: str | None = None


def signal_cli_not_found_message() -> str:
    """Error text for a signal-cli that isn't on PATH, naming the PATH searched."""
    return (
        f"signal-cli not found on PATH ({os.environ.get('PATH', '')}). "
        "Install it (macOS: brew install signal-cli, Linux: "
        "https://github.com/AsamK/signal-cli/releases). If it is installed and this "
        "is the background service, rerun: signal-mcp install-service"
    )


def detect_account() -> str:
    """Auto-detect linked Signal account number (cached).

    Reads accounts.json directly to avoid a slow signal-cli JVM cold-start.
    Falls back to `signal-cli listAccounts` if the file is missing.
    """
    global _account_cache
    if _account_cache is not None:
        return _account_cache

    # Fast path: parse accounts.json without spawning signal-cli
    if _ACCOUNTS_JSON.exists():
        try:
            data = json.loads(_ACCOUNTS_JSON.read_text())
            for acc in data.get("accounts", []):
                number = acc.get("number", "")
                if number.startswith("+"):
                    _account_cache = number
                    return _account_cache
        except Exception:
            pass  # fall through to signal-cli

    # Slow fallback: spawn signal-cli (takes ~15s on cold JVM start)
    try:
        result = subprocess.run(
            ["signal-cli", "listAccounts"],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise RuntimeError(signal_cli_not_found_message()) from None
    if result.returncode != 0:
        raise RuntimeError(f"signal-cli listAccounts failed: {result.stderr.strip()}")

    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith("Number:"):
            _account_cache = line.split(":", 1)[1].strip()
            return _account_cache
        if line.startswith("+"):
            _account_cache = line.split()[0]
            return _account_cache

    raise RuntimeError("No Signal account found. Run: signal-cli link --name 'MyDevice'")


MIN_SIGNAL_CLI_VERSION = (0, 13, 0)


def check_signal_cli_version() -> None:
    """Raise RuntimeError if signal-cli is missing or too old."""
    try:
        result = subprocess.run(
            ["signal-cli", "--version"],
            capture_output=True, text=True, timeout=10,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "signal-cli not found. Install it first:\n"
            "  macOS:  brew install signal-cli\n"
            "  Linux:  https://github.com/AsamK/signal-cli/releases"
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "signal-cli --version timed out. "
            "Ensure signal-cli is installed and working: signal-cli --version"
        )

    if result.returncode != 0:
        stderr = result.stderr.strip()
        raise RuntimeError(
            f"signal-cli exited with code {result.returncode}"
            + (f": {stderr}" if stderr else "")
        )

    match = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout)
    if not match:
        raise RuntimeError(
            f"Could not parse signal-cli version from: {result.stdout.strip()!r}"
        )
    version = tuple(int(x) for x in match.groups())
    if version < MIN_SIGNAL_CLI_VERSION:
        min_str = ".".join(str(x) for x in MIN_SIGNAL_CLI_VERSION)
        raise RuntimeError(
            f"signal-cli {'.'.join(str(x) for x in version)} is too old. "
            f"Minimum required: {min_str}. "
            "Upgrade: brew upgrade signal-cli"
        )


def get_account_data_dir(account: str) -> Path | None:
    """Return signal-cli's per-account data directory (contains msg-cache), or None."""
    try:
        data = json.loads(_ACCOUNTS_JSON.read_text())
    except Exception:
        return None
    for acc in data.get("accounts", []):
        if acc.get("number") == account:
            return _ACCOUNTS_JSON.parent / f"{acc['path']}.d"
    return None


def ensure_attachment_dir() -> Path:
    ATTACHMENT_DIR.mkdir(parents=True, exist_ok=True)
    return ATTACHMENT_DIR


def save_daemon_pid(pid: int) -> None:
    write_private(DAEMON_PID_FILE, str(pid))


def read_daemon_pid() -> int | None:
    try:
        return int(DAEMON_PID_FILE.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None


def clear_daemon_pid() -> None:
    DAEMON_PID_FILE.unlink(missing_ok=True)


# ── interprocess locks ───────────────────────────────────────────────────────
# OS advisory locks: the system releases them when the holder dies, so no stale lock is possible.
# The files are never unlinked (two processes could then each lock their own copy), and the pid
# written into them is for a human reading it, nothing else.

_WINDOWS = sys.platform == "win32"
_LOCK_BYTE = 1024  # Windows locks bytes, and locks are mandatory there: keep the pid readable
_LOCK_POLL = 0.05


class LockBusy(Exception):
    """Another holder has the lock."""


def _try_lock(fd: int) -> bool:
    if _WINDOWS:
        import msvcrt
        os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(fd: int) -> None:
    if _WINDOWS:  # elsewhere closing is enough; Windows releases "some time later" without this
        import msvcrt
        os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextmanager
def file_lock(path: Path, wait: float = 0.0, record_pid: bool = True):
    """Hold the lock on *path*, trying for *wait* seconds; raises LockBusy. Not reentrant."""
    private_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise LockBusy(f"{path} is held by another process")
            time.sleep(_LOCK_POLL)
        try:
            if record_pid:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, str(os.getpid()).encode())
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def file_lock_held(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        with file_lock(path, record_pid=False):
            return False
    except LockBusy:
        return True


def account_lock(wait: float = 0.0):
    return file_lock(ACCOUNT_LOCK_FILE, wait)


def account_lock_held() -> bool:
    return file_lock_held(ACCOUNT_LOCK_FILE)


lock_is_live = file_lock_held  # the name server.py's status still calls it by


# Background service paths (mirrors cli.py constants — kept here to avoid circular import)
_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / "com.signal-mcp.watch.plist"
_SYSTEMD_PATH = Path.home() / ".config" / "systemd" / "user" / "signal-mcp-watch.service"


def is_service_installed() -> bool:
    """Return True if the background message-capture service is installed."""
    return _PLIST_PATH.exists() or _SYSTEMD_PATH.exists()


# ── Webhook configuration ─────────────────────────────────────────────────────

def get_webhook_url() -> str | None:
    """Return the configured webhook URL, or None.

    Priority: SIGNAL_MCP_WEBHOOK env var → webhook.json config file.
    """
    env = os.environ.get("SIGNAL_MCP_WEBHOOK")
    if env:
        return env
    if WEBHOOK_CONFIG_FILE.exists():
        try:
            data = json.loads(WEBHOOK_CONFIG_FILE.read_text())
        except Exception as e:
            raise RuntimeError(f"Webhook config file {WEBHOOK_CONFIG_FILE} is corrupt: {e}") from e
        return data.get("url") or None
    return None


def set_webhook_url(url: str | None) -> None:
    """Persist (or clear) the webhook URL in the config file."""
    if url:
        write_private(WEBHOOK_CONFIG_FILE, json.dumps({"url": url}, indent=2))
    else:
        WEBHOOK_CONFIG_FILE.unlink(missing_ok=True)

"""The native macOS approval dialog, for an MCP client that cannot ask the human itself.

The program path and the script are constants and everything shown is passed as an argument, so no
message or file name can change what runs. Only the answer "Approve" counts; everything else refuses.
"""
import asyncio
import contextlib
import math
import sys
import time
import unicodedata

PLATFORM = sys.platform
OSASCRIPT = "/usr/bin/osascript"
TITLE = "Signal (via your AI assistant)"
# MCP clients commonly give up on a tool call after about 60 s: the whole approval has to be over by
# then, so that nobody approves a call the assistant has already been told failed.
SECONDS = 40
KILL_AFTER = 5  # backstop beyond SECONDS, if osascript does not give up by itself
TOTAL_SECONDS = 55  # including the file checks before and after the dialog

# `display dialog` does not promise to show long text, so only what fits a laptop screen is shown.
# Measured on screen: a row holds about 40 narrow characters but only 24 "W", and a long word starts on
# a new row. 28 rows of 16 points plus title and buttons stay under the 800 points of a small MacBook
# screen (not tried on one).
MAX_CHARS = 700
MAX_ROWS = 28
ROW_COLUMNS = 40
_WIDE_LATIN = "MWm@%"
# Padding can push text out of sight or wrap it to look like another line; stacked marks cover lines.
MAX_SPACE_RUN = 12
MAX_MARKS = 4
_BLANK_LETTERS = "\u115f\u1160\u2800\u3164\uffa0"  # render as space without being one

# argv: 1 title, 2 seconds, 3 text. The constant title comes first, so the text is never read as an
# osascript option. Cancel is the default and the cancel button.
SCRIPT = "\n".join([
    "on run argv",
    'set answer to display dialog (item 3 of argv) with title (item 1 of argv) buttons {"Cancel", "Approve"} '
    'default button "Cancel" cancel button "Cancel" with icon caution '
    "giving up after ((item 2 of argv) as integer)",
    "return (button returned of answer) & tab & ((gave up of answer) as text)",
    "end run",
])

_NOTHING = "nothing was sent or changed."
_open = False  # one dialog at a time


def available() -> bool:
    return PLATFORM == "darwin"


def clock() -> tuple[float, float]:
    # two clocks: one of them stands still while the Mac sleeps, the other can be set back
    return time.time(), time.monotonic()


def elapsed(started: tuple[float, float]) -> float:
    now = clock()
    return max(now[0] - started[0], now[1] - started[1])


def _columns(char: str) -> int:
    code = ord(char)
    if char == "\t":
        return 8
    if char in _WIDE_LATIN:
        return 2
    if code < 0x530 or 0x2010 <= code <= 0x2027:  # Latin, Greek, Cyrillic, common punctuation
        return 1
    # a few glyphs are many times wider than a letter
    if 0x2E3A <= code <= 0x2E3B or 0xFDFA <= code <= 0xFDFD or 0x12000 <= code <= 0x1467F:
        return ROW_COLUMNS
    return 2


def _padded(line: str) -> bool:
    spaces = marks = 0
    for char in line:
        if unicodedata.category(char) in ("Mn", "Me"):
            marks += 1  # drawn over what precedes, so it does not end a run of spaces
        else:
            marks = 0
            spaces = spaces + 1 if char.isspace() or char in _BLANK_LETTERS else 0
        if spaces > MAX_SPACE_RUN or marks > MAX_MARKS:
            return True
    return False


def _rows(line: str) -> int:
    """Screen rows one line takes, wrapping between words as the dialog does."""
    rows, used = 1, 0
    for word in line.split(" "):
        width = sum(map(_columns, word))
        if used and used + 1 + width > ROW_COLUMNS:
            rows, used = rows + 1, 0
        else:
            width += 1 if used else 0
        extra = max(0, math.ceil((used + width) / ROW_COLUMNS) - 1)  # a word longer than a row is cut
        rows, used = rows + extra, used + width - extra * ROW_COLUMNS
    return rows


def fits(text: str) -> bool:
    """Whether the dialog can be expected to show all of *text*."""
    if len(text) > MAX_CHARS or any(map(_padded, text.splitlines())):
        return False
    return sum(map(_rows, text.splitlines())) <= MAX_ROWS


async def ask(text: str) -> str | None:
    """None only when the human clicked Approve, otherwise why nothing may happen."""
    global _open
    if not fits(text):
        return (
            f"This is too long or too padded for the macOS approval dialog (at most {MAX_CHARS} characters, "
            f"about {MAX_ROWS} lines, {MAX_SPACE_RUN} spaces in a row and {MAX_MARKS} stacked marks), so "
            f"{_NOTHING} Change it, or use a client that supports elicitation."
        )
    if _open:
        return f"Another approval dialog is already open, so {_NOTHING} Try again after it is answered."
    _open = True
    try:
        return await _show(text)
    finally:
        _open = False


async def _show(text: str) -> str | None:
    unavailable = (
        "SIGNAL_MCP_CONFIRM_SENDS is on, but this MCP client cannot ask you for approval and the "
        f"macOS dialog could not be shown, so {_NOTHING}"
    )
    unanswered = f"The approval dialog was not answered within {SECONDS} seconds; {_NOTHING}"
    started = clock()
    try:
        process = await asyncio.create_subprocess_exec(
            OSASCRIPT, "-e", SCRIPT, TITLE, str(SECONDS), text,
            stdin=asyncio.subprocess.DEVNULL,  # our stdin is the MCP connection
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, ValueError):
        return unavailable
    try:
        out, err = await asyncio.wait_for(process.communicate(), SECONDS + KILL_AFTER)
    except TimeoutError:
        return unanswered
    finally:
        if process.returncode is None:  # timed out or cancelled: take the dialog off the screen
            with contextlib.suppress(ProcessLookupError):
                process.kill()
    if elapsed(started) > SECONDS + KILL_AFTER:
        return f"The approval arrived too late to count; {_NOTHING}"
    if process.returncode == 0:
        if out == b"Approve\tfalse\n":
            return None
        if out.endswith(b"\ttrue\n"):
            return unanswered
        if out != b"Cancel\tfalse\n":
            return unavailable
    elif b"(-128)" not in err:
        return unavailable
    return f"You did not approve this; {_NOTHING}"

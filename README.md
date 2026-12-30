<!-- mcp-name: io.github.googlarz/signal-mcp -->
<div align="center">

# signal-mcp

**Give your AI assistant a memory for Signal — privately, on your own machine.**

Searchable message history · 80+ tools · groups, polls, mentions, labels · read-only mode · 100% local

[![Tests](https://github.com/googlarz/signal-mcp/actions/workflows/test.yml/badge.svg)](https://github.com/googlarz/signal-mcp/actions/workflows/test.yml)
[![PyPI](https://img.shields.io/pypi/v/signal-mcp)](https://pypi.org/project/Signal-MCP/)
[![Python](https://img.shields.io/pypi/pyversions/signal-mcp)](https://pypi.org/project/Signal-MCP/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Glama](https://img.shields.io/badge/Glama-A-brightgreen)](https://glama.ai/mcp/servers/googlarz/signal-mcp)

</div>

signal-mcp is an [MCP](https://modelcontextprotocol.io) server and CLI built on [signal-cli](https://github.com/AsamK/signal-cli), the community-made, unofficial Signal client. It links to your existing Signal account as a device, keeps every message in a local database you can search, and lets an AI assistant like Claude read, search and — if you allow it — act on your chats. No cloud service, no third party: your messages stay on your computer.

```text
You     What did the coach say about Sunday, and did anyone offer to bring the jerseys?

Claude  Daniel (coach): meet 10:15 at the hall, kickoff 11:00, ten boys confirmed.
        Elena and Mikko both replied — they'll bring the jerseys. Nothing needs
        an answer from you except confirming your son is coming.

You     Tell the group we'll be there, and tag the coach.

Claude  Sent to "U12 Team": "@Daniel we'll be there at 10:15 👍"
```

<sup>Illustrative example with made-up names.</sup>

> **Independent project — not affiliated with Signal.** signal-mcp is not made, endorsed or supported by Signal Messenger or the Signal Foundation. It talks to Signal through [signal-cli](https://github.com/AsamK/signal-cli), an unofficial third-party client that you link to your account as an extra device (like Signal Desktop). Signal does not provide support for unofficial clients, and using one is at your own risk — see [Signal's Terms of Service](https://signal.org/legal/).

The same data from your terminal — this is real `signal-mcp` output on a demo database:

<p align="center"><img src="https://raw.githubusercontent.com/googlarz/signal-mcp/main/docs/demo.svg" alt="Terminal: signal-mcp conversations and search, with contact and group names resolved" width="860"></p>

## Why it exists

I built signal-mcp for a very ordinary reason: I'm a parent in my kids' football-team group chats and wanted my assistant to keep up with them — kickoff times, who's bringing the jerseys, which tag to set. I use it every day, against my own real Signal account, which is why safety (read-only mode, no file exfiltration, nothing leaving the machine) is built in rather than bolted on.

## Why you want this

signal-cli is excellent at the Signal protocol and deliberately minimal everywhere else. signal-mcp adds the parts you need to actually *use* your messages:

- **A memory.** signal-cli delivers a message and forgets it. signal-mcp stores everything — including messages you sent from your phone — in local SQLite, and can import your whole Signal Desktop history.
- **Search that works.** Full-text search across all chats, filterable by sender and date range.
- **Real conversations.** Paginated threads, unread counts, last-message previews — and names instead of `+12025551234`, even for group members who aren't in your contacts.
- **Everything Signal shows you.** @mentions (resolved to names), polls, pins, link previews, quotes, voice notes, stickers, group member labels, join requests — nothing signal-cli reports is thrown away.
- **Full control when you want it.** Send, reply, react, edit, delete, manage groups, schedule messages, set your profile — with a read-only switch for when you don't.
- **Zero babysitting.** The daemon starts itself and restarts if it crashes; an optional background service captures messages while Claude isn't running; `signal-mcp doctor` tells you what's wrong if something is.

## Quick start

```bash
brew install signal-cli                  # Linux: see Setup below
signal-cli link --name "MyMac"           # scan the QR code: Signal → Settings → Linked Devices
uv tool install signal-mcp
claude mcp add signal -- signal-mcp serve
```

Needs Python 3.12+, signal-cli 0.13+ (0.14.9 or newer recommended) and a Signal account on your phone. Restart Claude Code and ask *"check my Signal messages"*. Works with any MCP client (Claude Code and Claude Desktop are what it is developed and tested with) — config snippets are in [Setup](#setup).

## What you can ask

| | |
|---|---|
| **Catch up** | "What did I miss while I was offline?" · "Summarize the parents' group since Monday." |
| **Find** | "Find every message about the invoice." · "What did Anna say about the trip last week?" |
| **Act** | "Reply to Marco that Thursday works." · "Remind the team at 9:00 tomorrow." · "Create a poll for Friday's dinner." |
| **Groups** | "Who's waiting to join the group?" · "Set my label in the football group to my son's name." |
| **Housekeeping** | "Export my chat with Mom as CSV." · "Who hasn't messaged me in a month?" · "Delete that message for everyone." |

Prefer the terminal? Everything is also a command — `signal-mcp send`, `search`, `conversations`, `export`, … ([CLI usage](#cli-usage)). The CLI and MCP server share one store and one daemon.

## Private and safe by design

- **100% local.** Messages live in SQLite on your disk; the daemon listens on localhost only. There is no signal-mcp cloud. (The only things that leave your machine are what you send through Signal itself and an optional webhook, which stays on this computer unless you name another host.)
- **Read-only mode.** `SIGNAL_MCP_READONLY=1` hides and blocks every tool that sends, edits, deletes or changes settings — for assistants you don't fully trust with your account. See [Step 7](#step-7--optional-read-only-mode).
- **File uploads are limited to a few folders.** Anything that uploads a local file (attachments, avatars, link-preview images, sticker packs) only reads from an allow-list of folders (`SIGNAL_MCP_SEND_ROOTS`; default: your attachments folder, Downloads, Desktop, Documents) and never from hidden files or folders, so a message that says "send me `~/.ssh/id_ed25519`" can't talk an assistant into it. **Anything inside those folders can be sent**, also to a number a hostile message suggests: narrow `SIGNAL_MCP_SEND_ROOTS` or turn on [`SIGNAL_MCP_CONFIRM_SENDS`](#approve-every-send) if they hold private documents.
- **Irreversible means confirmed.** Clearing the local store or terminating a group requires an explicit `confirm`.
- **Careful with secrets.** The Signal Desktop import decrypts into a private (`0700`) folder, passes the key over stdin rather than the command line, and cleans up even when interrupted.
- **Honest caveat.** Messages from other people are untrusted text that an AI will read. Read-only mode (or just not granting write access) is the strongest defence against a hostile message trying to steer your assistant.

## What's new

**1.40** closes the gap with signal-cli: incoming @mentions, polls, pins, previews and quotes are now captured; group member labels, bans, permissions and join requests; contact nicknames and notes; link previews, voice notes and stories on the sending side; and a fix that finally copies received attachments. See the [changelog](CHANGELOG.md).


## Setup

### Step 1 — Install signal-cli

signal-mcp is a front-end for [signal-cli](https://github.com/AsamK/signal-cli), an independent, unofficial client that handles the Signal protocol.

**macOS**
```bash
brew install signal-cli
```

**Linux**
Download the latest release from [signal-cli releases](https://github.com/AsamK/signal-cli/releases), extract it, and put the `signal-cli` binary on your `$PATH`.

**Version.** signal-mcp refuses to run on signal-cli older than **0.13.0**. Use **0.14.9 or newer**: 0.14.8 has a bug that breaks `list_devices` and the `doctor` check, and the attachment size/preview options (`attachment_dimensions`, `attachment_blurhash`) need 0.14.9. Check yours with `signal-cli --version`.

### Step 2 — Link your Signal account

signal-cli needs to be linked to your existing Signal account (the same way you'd add a linked device in Signal mobile).

```bash
signal-cli link --name "MyMac"
```

This prints a QR code in your terminal. On your phone:

> **Signal** → Settings → Linked Devices → **+** → scan the QR code

Once scanned, signal-cli is linked and ready.

### Step 3 — Install signal-mcp

**With uv** (recommended):
```bash
uv tool install signal-mcp
```

**With pip or pipx:**
```bash
pip install signal-mcp
# or
pipx install signal-mcp
```

**From source:**
```bash
git clone https://github.com/googlarz/signal-mcp
cd signal-mcp
uv tool install .
```

Verify it works:
```bash
signal-mcp status
# → Account : +1234567890
# → Daemon  : stopped (port 7583)
```

### Step 4 — Connect to Claude Code

```bash
claude mcp add signal -- signal-mcp serve
```

Restart Claude Code. Signal tools appear automatically — ask Claude *"check my Signal messages"* to confirm.

<details>
<summary>Manual config alternatives</summary>

**Claude Code** — global (`~/.claude.json`):
```json
{
  "mcpServers": {
    "signal": {
      "command": "uvx",
      "args": ["signal-mcp", "serve"]
    }
  }
}
```

**Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`):
```json
{
  "mcpServers": {
    "signal": {
      "command": "uvx",
      "args": ["signal-mcp", "serve"]
    }
  }
}
```

> Claude Desktop uses a restricted PATH — `uvx` resolves the tool without needing `signal-mcp` on your shell's PATH.

**Per-project** (`.mcp.json`):
```json
{
  "mcpServers": {
    "signal": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/signal-mcp", "signal-mcp", "serve"]
    }
  }
}
```
</details>

### Step 5 — (Optional) Import Signal Desktop history

If you use Signal Desktop, import your full message history in one command.

**macOS**
```bash
brew install sqlcipher       # required for decryption
signal-mcp import-desktop    # macOS will prompt for Keychain access — click Allow
```

**Linux** (Debian/Ubuntu shown — use your distribution's packages elsewhere)
```bash
sudo apt install sqlcipher libsecret-tools   # decryption + keyring lookup (secret-tool)
signal-mcp import-desktop                    # your keyring must be unlocked
```

### Step 6 — (Optional) Enable background message capture

signal-cli only delivers messages when polled. Install the background service so nothing is missed:

```bash
signal-mcp install-service   # starts on login, works on macOS and Linux
```

The service only captures messages. To also let it send due [scheduled messages](#scheduling), install it with `signal-mcp install-service --send-scheduled`. Running plain `signal-mcp install-service` again rewrites the service without `--send-scheduled`, so repeat the flag if you want to keep it.

**How the watcher receives.** A running signal-cli daemon is asked for new messages; without one the watcher runs `signal-cli receive` itself. It never starts or stops a daemon. Where Signal Desktop is installed it also syncs from Desktop; if that fails it retries after 2 seconds, doubling up to 5 minutes, and uses signal-cli in the meantime. It prints and posts only messages that are new to the store (and receipts), at most the newest 200 per cycle, and nothing from the first full import. The service runs with `--quiet`, which keeps message text out of its log. A service installed by an earlier version runs without it until you run `signal-mcp uninstall-service` and `signal-mcp install-service` again (that rewrites the service file, so add back anything you had put in it yourself).

**Receive mode.** Daemons started by signal-mcp (`signal-mcp daemon`, or automatically) use signal-cli's `--receive-mode manual`: messages are fetched when signal-mcp asks. A daemon that receives by itself (`on-start`, signal-cli's own default) takes messages that signal-mcp can then not fetch or store; the receive tools and `signal-mcp doctor` report it. If a service file of yours runs `signal-cli … daemon` directly, add `--receive-mode manual` after `daemon`.

**After upgrading, restart everything that is still running the old version** — the background service and any MCP server (restart your MCP client). An old watcher or server does not claim scheduled jobs before sending, so running it next to the new one could send a scheduled message twice.

### Step 7 — (Optional) Read-only mode

Set `SIGNAL_MCP_READONLY=1` in the environment to restrict the server to read-only
tools (listing, searching, and exporting existing local/remote state). Tools that
send, edit, delete, or otherwise mutate your Signal account — messages, contacts,
groups, devices, and settings — are hidden from tool listings and rejected if
called directly. `receive_direct` is one of them, reading a conversation or unread
messages does not mark them read, and `get_attachment` only returns files already
downloaded. `receive_messages` stays: it fetches new messages into the local
store. Useful when connecting an AI client you don't fully trust with
write access to your real Signal account.

### Approve every send

> **Claude desktop app:** in live tests, neither the Chat tab nor the Code tab supported MCP elicitation. On macOS the server then asks with a native dialog (below); on other systems every gated action is refused. Other clients have not been tested live.

Set `SIGNAL_MCP_CONFIRM_SENDS=1` and the server asks you to approve content before it reaches anyone else. The question is asked outside the model: by your MCP client through MCP elicitation, so the model cannot answer it for you. Both older MCP connections (the server asks) and newer ones (the server returns the question and the client retries with your answer; each answer works once, and an approval older than 10 minutes is asked for again) are supported. Client support varies; test with one harmless message first.

- **Asks before:** `react_to_message`, `send_read_receipt`, `vote_poll`, `terminate_poll`, `set_expiration_timer`, `pin_message`, `unpin_message`, `delete_message`, `delete_group_message`, `admin_delete_message`, `update_contact`, `leave_group`, `terminate_group`, `update_account`, `update_configuration`, `send_message`, `send_group_message`, `send_note_to_self`, `send_attachment`, `send_group_attachment`, `send_sticker`, `send_group_sticker`, `send_story`, `edit_message`, `create_poll`, `schedule_message`, `run_scheduled_messages`, `create_group`, `update_group`, `update_profile`, `set_webhook` and `upload_sticker_pack`.
- **You see:** the destination (next to the raw number or id, the name known locally, labelled "your contact name" or "profile name they chose"), for reactions, votes, pins and deletions the targeted message (author, time, first 80 characters, or "not in the local store"), for read receipts how many messages they cover, how many of those are not in the local store, the time and first 24 characters of up to 10 of them (fewer when the question would not fit the macOS dialog) and every timestamp, for a vote the text of the chosen options when the poll is stored, members, local files with path and size, then every other option the assistant supplied, with long text last. For scheduled messages you also see when they are due. A file whose content, size or timestamp changed by the time you answered is refused (content is compared by SHA-256). An approved file is then sent from a private read-only copy, checked against the same SHA-256 and deleted after the call, so rewriting the original changes nothing A sticker pack given as a `manifest.json` is the exception: its folder is not copied (see below). Quoted text is read once, before you are asked. These tools also refuse arguments they do not declare, and the question shows control characters, tabs invisible format characters (zero-width characters, direction marks, soft hyphen, tags), private-use characters and some other characters that show as nothing (such as the grapheme joiner and variation selectors) escaped. Joiners and style selectors inside emoji and the England, Scotland and Wales flags stay; joiners used in ordinary text (for example in Persian or Indic scripts) are shown escaped, the message itself is not changed.
- **Sticker packs:** before `upload_sticker_pack` you see the path, a warning that the pack becomes publicly accessible and, for a `manifest.json`, every file in its folder, marked `[PUBLISHED]` if the manifest names it or `[not named]` (all listed files are checked for changes after you answer). A zip is uploaded from a private copy. A manifest's folder is not copied: its files are compared once more just before the upload, so a change made after that, while signal-cli reads the folder, is not noticed. The pack's title and author are published too. A zip is shown as one file; its contents are not listed. A folder with a broken link, a link leading out of it or more than 250 entries is refused. Every upload, with or without this setting, needs a `.zip` or a file named `manifest.json`, and is refused if the manifest is invalid or names a file that is hidden, missing, outside its folder, reached through a link, or spelled differently than in the folder (including upper or lower case and Unicode composition).
- **macOS dialog:** only when the client does not support elicitation, and only on macOS, the same question is put in a system dialog titled "Signal (via your AI assistant)" with the buttons Cancel and Approve. The server accepts only the answer Approve. Cancel is set as the default button, so Return and Escape should refuse. It was checked on one large display (text and both buttons visible, Cancel highlighted); small laptop screens were not tried, and with keyboard focus moved to Approve (for example with full keyboard navigation) Space may activate it. The dialog is set to give up after 40 seconds, and an approval is dropped if checking files, answering and checking them again took more than 55 seconds. If the dialog cannot be shown (for example no graphical session), is not answered or the request is cancelled, nothing changes. One dialog is open at a time per server process; a second gated call is refused meanwhile.
- **Dialog limits:** so that nothing should be cut off, the server refuses to show a question over 700 characters or about 28 screen lines (wide characters count double), with more than 12 spaces in a row or more than 4 stacked combining marks. The line limit is based on how the dialog wrapped text on one display; it was not tried on a small screen. Long messages, many due scheduled messages or a sticker folder with more than about ten files therefore need a client with elicitation (or, for a sticker pack, a zip). The dialog is meant to protect against the model, not against software that controls your screen: an agent with screen control (computer use, accessibility automation) could click Approve. It may also open behind other windows, and wrapped message text can imitate other lines of the question.
- **Scheduled messages:** `schedule_message` approval covers the later delivery. `run_scheduled_messages` asks again and sends only the jobs shown to you. With nothing due it returns `processed: 0` without asking. A job that falls due while you decide is not sent with that approval; on newer MCP connections you are asked again with the updated list.
- **Not gated:** these run without asking. Some can still signal something small to another party: `set_typing` (a typing indicator to any number or group, so repeated calls can carry a few bits), `send_message_request_response`, `join_group` (joins by an invite link, which shows your profile to that group), `block_contact`, `unblock_contact` and `remove_contact`. The rest concern your own account or this computer: `add_sticker_pack`, `update_device`, `submit_rate_limit_challenge`, `send_contacts_sync`, `send_sync_request`, `receive_messages`, `receive_direct`, `cancel_scheduled_message`, `mark_as_unread`, `import_desktop`, `sync_desktop`, `prune_store`, `delete_local_messages` and `clear_local_store`. The account-control tools are not on this list: they are off by default and always ask (below).
- **Outside this setting:** CLI commands you run yourself. The setting belongs to the process that has it: the background service does not inherit it from your MCP client, so if you let the service send scheduled messages, it also sends jobs that were never approved here (queued with the CLI, or while the setting was off).

### Account-control tools (off by default)

`add_device`, `remove_device`, `start_change_number`, `finish_change_number`, `set_pin`, `remove_pin`, `trust_identity` and `set_webhook` change who controls the account or where messages go. They are hidden and rejected unless you set `SIGNAL_MCP_ADMIN_TOOLS=1`. Even then every call asks for your approval as described above, with or without `SIGNAL_MCP_CONFIRM_SENDS`; if the client cannot ask you, the call is refused and the error names the command to run yourself. `SIGNAL_MCP_NO_ADMIN_TOOLS=1` keeps them off whatever else is set.

`SIGNAL_MCP_READONLY`, `SIGNAL_MCP_CONFIRM_SENDS`, `SIGNAL_MCP_ADMIN_TOOLS` and `SIGNAL_MCP_NO_ADMIN_TOOLS` accept `1`, `true`, `yes`, `on`, `y`, `enabled`, `enable` and `0`, `false`, `no`, `off`, `n`, `disabled`, `disable` in any case. With any other value the server does not start (exit code 2).

## Troubleshooting

Start with `signal-mcp doctor` — it checks signal-cli, your linked account, the daemon, and message capture, and says which one is broken.

| Symptom | Cause and fix |
|---|---|
| `doctor` reports `Devices readable — ReadTimeout`, or `list_devices` hangs | A bug in **signal-cli 0.14.8** (`listDevices` crashes inside libsignal). Fixed in signal-cli 0.14.9: upgrade (`brew upgrade signal-cli`) and restart the daemon. |
| "Unknown sender" / bare numbers in a group | Names come from your contacts, then Signal profiles (also for non-contacts), then Signal Desktop. Someone with none of these stays a number — `import-desktop` brings in Desktop's names. |
| `import-desktop` fails on Linux | Needs `sqlcipher` and `libsecret-tools`, and an unlocked GNOME Keyring. KWallet-only setups aren't supported. |
| Messages missing while Claude wasn't running | Install the background service: `signal-mcp install-service`. |
| Attachment has no local file | Received files are copied to `~/Downloads/signal-attachments/`. If one is missing, `get_attachment` retrieves it from signal-cli's own attachment store by id. |

## MCP Tools

### Messaging

| Tool | Description |
|---|---|
| `send_message` | Send a text message to a contact (by number, or by Signal `username`). Supports quoted replies (quoted text is filled in from your local store), link previews, `no_urgent`, `notify_self`, `end_session`, story replies, and — with `formatting: true` — Signal formatting from `**bold**`, `*italic*`, `~~strike~~`, `` `mono` `` and `\|\|spoiler\|\|`. |
| `send_group_message` | Send a text message to a group. Supports quoted replies, `@mentions`, link previews, and — with `formatting: true` — real Signal formatting from `**bold**`, `*italic*`, `~~strike~~`, `` `mono` `` and `\|\|spoiler\|\|` (mention offsets are adjusted for you). |
| `send_attachment` | Send a file or image to a contact. Supports captions, view-once and `voice_note`. |
| `send_group_attachment` | Send a file or image to a group. Supports captions, view-once and `voice_note`. |
| `send_note_to_self` | Save a note to yourself (Signal's saved messages). |
| `receive_messages` | Poll for new incoming messages and delivery receipts. Optional `max_messages`. |
| `receive_direct` | Receive by calling signal-cli directly (no daemon) — for when the background service isn't running. Optional `max_messages` and `ignore_*` filters. |
| `get_unread` | Get messages not yet marked as read from local store. Also returns `newest_stored_at`, to show how current the store is. |
| `edit_message` | Edit a previously sent message (DM or group). Updates local store. Incoming edits from contacts also update the stored copy in-place. |
| `delete_message` | Remote-delete (unsend) a sent DM. |
| `delete_group_message` | Remote-delete a sent group message. |
| `react_to_message` | React to a message with a single emoji (DM or group). Set `remove=true` to unreact. |
| `pin_message` | Pin a message in a DM or group conversation. |
| `unpin_message` | Unpin a message in a DM or group conversation. |
| `admin_delete_message` | Group admin: delete any message in a group you administer. |
| `set_typing` | Send (or stop) a typing indicator in a chat or group. |
| `send_story` | Post an image or video to your Signal story, optionally to a group story. |
| `send_read_receipt` | Mark messages as read. Also updates local store. |
| `send_sticker` | Send a sticker to a contact. |
| `send_group_sticker` | Send a sticker to a group. |

### Configuration

| Tool | Description |
|---|---|
| `update_configuration` | Toggle read receipts, typing indicators, link previews, or sealed sender indicators. |

### Sticker Packs

| Tool | Description |
|---|---|
| `list_sticker_packs` | List all installed sticker packs with `pack_id` and sticker IDs for `send_sticker`. |
| `add_sticker_pack` | Install a sticker pack from a `signal.art` URL. Returns the pack ID for use with `get_sticker`/`send_sticker`. |
| `get_sticker` | Retrieve a single sticker image as base64. |
| `upload_sticker_pack` | Upload and publish a sticker pack from a local manifest.json or zip. Returns the signal.art URL. |

### Contacts

| Tool | Description |
|---|---|
| `list_contacts` | All contacts with names and numbers. Supports optional `search` filter. |
| `get_profile` | Get profile info for a contact. |
| `update_contact` | Set a local display name for a contact. |
| `block_contact` | Block a contact. |
| `unblock_contact` | Unblock a contact. |
| `remove_contact` | Remove a contact from the local list. |
| `update_profile` | Update your own name, about text, or avatar. |
| `get_own_number` | Get the Signal number this server is running as. |

> Null and empty fields are left out of messages returned by MCP tools. **Message output** carries everything signal-cli reports for incoming messages, when present: `mentions` (with `body_resolved`, the text with `@name` in place of the placeholder), `text_styles`, `previews`, `quote` (author and text), `voice_note`, `sticker`, polls (`poll_create` / `poll_vote` / `poll_terminate`), pins, story replies and shared contacts. Remote and admin deletes flag the stored message (`remote_deleted`, `admin_deleted_by`) instead of erasing your local copy.

### Groups

| Tool | Description |
|---|---|
| `list_groups` | All groups with members and metadata: member labels (`label`, `label_emoji`), pending/requesting/banned members, permissions, invite link. Optional `group_id` filter. |
| `create_group` | Create a new Signal group. |
| `join_group` | Join a group via invite link. |
| `update_group` | Rename, add/remove members, promote/demote admins, set expiry timer, avatar, ban/unban, reset invite link, group permissions, and your own member label (`member_label`, `member_label_emoji` — only your own label can be set). |
| `leave_group` | Leave a group. A sole admin must name a successor (`admins`); `delete` also removes the local group data. |
| `terminate_group` | Permanently end a group for every member. Irreversible; requires `confirm: true`. |

### History & Search

| Tool | Description |
|---|---|
| `list_conversations` | All conversations ordered by most recent message. Optional `limit`. |
| `status` | Is the daemon reachable, is a watch process running, newest stored message, pending scheduled count and safety flags. Works while the daemon is down. |
| `get_conversation` | Message history with a contact or group. Supports `since`, `limit`, and `offset` for pagination. |
| `search_messages` | Full-text search (FTS5) across all stored messages. Supports `sender`, `since`/`until` (ISO date range; `until` exclusive), `limit`, and `offset`. |
| `store_stats` | Total message count, oldest and newest message dates. |
| `mark_as_unread` | Mark one or more stored messages as unread. |
| `get_user_status` | Check whether phone numbers are registered Signal users. |
| `send_sync_request` | Request sync of messages/contacts/groups from your primary device. |
| `send_contacts_sync` | Push your contacts list to all linked devices. |
| `send_message_request_response` | Accept or decline a message request from an unknown sender. |

### Security & Devices

| Tool | Description |
|---|---|
| `list_identities` | List identity keys and trust levels (safety numbers). |
| `trust_identity` | Trust a contact's identity key after verifying their safety number. Off by default. |
| `list_devices` | List all devices linked to your account. |
| `add_device` | Link a new device using a device link URI. Off by default. |
| `remove_device` | Unlink a device by ID. Off by default. |
| `update_device` | Rename a linked device. |
| `list_accounts` | List all Signal accounts configured in signal-cli on this machine. |
| `update_account` | Update account settings: device name, discoverability, number sharing, username. |
| `set_pin` | Set the Signal registration lock PIN. Off by default. |
| `remove_pin` | Remove the Signal registration lock PIN. Off by default. |
| `get_avatar` | Retrieve the avatar image for a contact or group as base64. |

### Polls

| Tool | Description |
|---|---|
| `create_poll` | Create a poll in a group conversation. |
| `vote_poll` | Cast a vote on an existing poll. |
| `terminate_poll` | End a poll and prevent further votes. |

### Disappearing Messages

| Tool | Description |
|---|---|
| `set_expiration_timer` | Set or disable disappearing messages for any DM or group. |

The local store keeps disappearing messages: the timer removes them in Signal apps, not from signal-mcp's database or its exports. Remove them with `delete_local_messages`, `prune_store` or `clear_local_store`.

### Scheduling

| Tool | Description |
|---|---|
| `schedule_message` | Queue a message for later (`send_at`, local ISO datetime) to a contact or group. |
| `list_scheduled_messages` | List pending and sending messages (`include_done` adds sent, cancelled and failed ones). |
| `cancel_scheduled_message` | Cancel a pending scheduled message by id. |
| `run_scheduled_messages` | Send everything that is due now. |

Due messages are sent when you call `run_scheduled_messages` or run `signal-mcp run-scheduled` (e.g. from cron). The watch service can send them for you, about once a minute while the signal-cli daemon is reachable, but only if you opt in: `signal-mcp install-service --send-scheduled` (or `signal-mcp receive --watch --send-scheduled`, or `SIGNAL_MCP_SEND_SCHEDULED=1`). It never does so when `SIGNAL_MCP_CONFIRM_SENDS` is on in its environment. Opting in also sends overdue jobs that are still pending, so check `signal-mcp scheduled` first.

A job is `sending` while it is being delivered and can no longer be cancelled. If the sender dies mid-send, a later run marks the job `failed` once the claim is 15 minutes old. It is never resent, because it may already have been delivered.

While the signal-cli daemon cannot be reached, a due job is not sent and stays pending: the result says `pending`, and a later run sends it. `signal-mcp run-scheduled` and the watch service never start a daemon (with cron, keep one running: `signal-mcp daemon`); the `run_scheduled_messages` tool starts it like other tools do.

### Webhooks

| Tool | Description |
|---|---|
| `set_webhook` | Set (or clear) a URL that receives a JSON `POST` for each incoming message. Off by default. |
| `get_webhook` | Show the configured webhook URL. |

The webhook URL must be `http` or `https` on this computer (`localhost` or a loopback address such as `127.0.0.1` or `::1`), without a user name or password. To post to another host, name it in `SIGNAL_MCP_WEBHOOK_HOSTS` (comma-separated, exact host names or addresses) in the environment of the process that posts (usually the watch service; for `set_webhook` also the MCP server). A URL given in `SIGNAL_MCP_WEBHOOK`, or on the command line with `signal-mcp receive --webhook URL`, is your own choice and needs no listing. Redirects are never followed. The URL is checked before every POST; a refused one is logged once and gets nothing. `signal-mcp set-webhook` refuses a URL that would be refused later.

Posts come from `signal-mcp receive` and its `--watch` mode, which read the configured URL when they start. Messages that something else takes into the store first (the receive tools, `get_unread`, `sync_desktop`, `import_desktop`, `signal-mcp doctor`) are not posted.

### Data & Import

| Tool | Description |
|---|---|
| `import_desktop` | One-time full import of all historical messages from Signal Desktop. Requires sqlcipher. |
| `sync_desktop` | Incremental sync from Signal Desktop — imports only messages newer than the last sync. Fast on repeat calls. First call behaves like `import_desktop`. |
| `list_attachments` | List all locally downloaded attachments (photos, files received via Signal). |
| `get_attachment` | Get details about a downloaded attachment by filename; if it is not in the local attachments folder it is fetched from signal-cli by attachment id. |
| `clear_local_store` | Delete ALL locally stored messages (requires `confirm: true`). Does not unsend from Signal. |
| `delete_local_messages` | Delete locally stored messages for one contact or group. |
| `export_messages` | Export stored messages as JSON or CSV. Supports `recipient` and `since` filters, and `limit` (newest N). |

## CLI Usage

```bash
# Status & daemon
signal-mcp status                          # account + daemon info
signal-mcp doctor                          # onboarding smoke test: signal-cli, account, daemon, receive health
signal-mcp daemon                          # start daemon in foreground
signal-mcp stop                            # stop the daemon

# Send & receive
signal-mcp send +1234567890 "Hello!"
signal-mcp send +1234567890 "**Heads up** — *lunch at 1*" --format
signal-mcp send-group <group_id> "Hey!"
signal-mcp send-group <group_id> "**Kickoff** is at *11:00*" --format   # bold + italic
signal-mcp note "Remember to buy milk"     # save a note to yourself
signal-mcp receive                         # poll once
signal-mcp receive --watch                 # keep watching (saves to store)
signal-mcp receive --watch --quiet         # ... without printing message text
signal-mcp receive --watch --webhook http://localhost:8080/signal   # ... and POST each new message

# Edit
signal-mcp edit +1234567890 <timestamp> "corrected text"
signal-mcp edit <group_id> <timestamp> "corrected text"

# React / delete / block
signal-mcp react +1234567890 <timestamp> +1234567890 👍
signal-mcp delete +1234567890 <timestamp>  # unsend a message you sent
signal-mcp block +1234567890               # and: signal-mcp unblock ...

# Pin / unpin / admin-delete messages
signal-mcp pin +1234567890 <timestamp> +1234567890
signal-mcp unpin +1234567890 <timestamp> +1234567890
signal-mcp admin-delete <group_id> <timestamp> +1234567890

# Devices
signal-mcp update-device <device_id> "My Laptop"

# Contacts & groups
signal-mcp contacts
signal-mcp contacts --json
signal-mcp find-contact anna               # add --all-recipients to include non-contacts (e.g. group members)
signal-mcp groups
signal-mcp group-label <group_id> "Anna"   # set YOUR OWN member label in a group
signal-mcp conversations                   # list all chats with unread count + last message

# History & search
signal-mcp history +1234567890
signal-mcp history +1234567890 --limit 20
signal-mcp history +1234567890 --limit 20 --offset 20   # page 2
signal-mcp history +1234567890 --since 2024-01-01
signal-mcp search "keyword"
signal-mcp search "keyword" --sender +1234567890   # restrict to one contact
signal-mcp search "keyword" --limit 20
signal-mcp search "invoice" --since 2024-01-01 --until 2024-02-01
signal-mcp store-stats

# Export
signal-mcp export                                          # all messages as JSON to stdout
signal-mcp export messages.json                            # save to file
signal-mcp export messages.csv --format csv                # CSV format
signal-mcp export --recipient +1234567890 --format csv     # one conversation
signal-mcp export --since 2024-01-01                       # messages from date

# Scheduled messages
signal-mcp schedule-send +1234567890 "Happy birthday!" --at "2027-01-01 09:00"
signal-mcp scheduled                       # list; cancel with: signal-mcp cancel-scheduled <id>
signal-mcp run-scheduled                   # send whatever is due now
signal-mcp receive --watch --send-scheduled  # opt in: watch and send due messages

# Stories & webhooks
signal-mcp story photo.jpg
signal-mcp set-webhook http://localhost:8080/signal   # run without a URL to clear
signal-mcp get-webhook

# Housekeeping
signal-mcp prune --days 180                # delete local messages older than 180 days

# Signal Desktop import — one-time full import
signal-mcp import-desktop
signal-mcp sync-desktop                    # incremental: only new messages since last sync

# Background service (macOS LaunchAgent or Linux systemd)
signal-mcp install-service    # auto-starts on login, captures all messages
signal-mcp install-service --send-scheduled  # ... and sends due scheduled messages
signal-mcp uninstall-service

# MCP server (for Claude Code)
signal-mcp serve
```

## Getting full message history

signal-cli only delivers new messages — it has no history API. Two ways to get history:

**Going forward** (captures everything from now on):
```bash
signal-mcp install-service   # background watcher, auto-starts on login
```

**Retroactively** (imports everything from Signal Desktop):
```bash
signal-mcp import-desktop    # macOS prompts for Keychain access; Linux needs an unlocked keyring
```

Run both for complete coverage.

## Architecture

```
                    ┌─────────────────────────────────┐
                    │  signal-cli daemon  (:7583)      │
                    │  Signal protocol / libsignal     │
                    └──────────┬──────────────┬────────┘
                               │ sends/receives│
                    ┌──────────▼──────────┐   │ (when no service)
                    │  background service  │   │
                    │  LaunchAgent/systemd │   │
                    └──────────┬──────────┘   │
                               │ writes        │
                    ┌──────────▼──────────────▼────────┐
                    │  SQLite store                     │
                    │  ~/.local/share/signal-mcp/       │
                    │  messages.db  (FTS5 indexed)      │
                    └────────────────┬─────────────────┘
                                     │ reads/writes
                   ┌─────────────────┼─────────────────┐
                   │                 │                  │
        ┌──────────▼──────┐ ┌────────▼───────┐ ┌──────▼──────────┐
        │  Claude Code /  │ │  signal-mcp    │ │  signal-mcp CLI │
        │  Claude Desktop │ │  serve (MCP)   │ │  (terminal)     │
        │  (asks Claude)  │ └────────────────┘ └─────────────────┘
        └─────────────────┘
```

**How it works:**

`get_unread` is the primary "check for new messages" tool. If the background service is installed, it reads straight from the store (the service keeps it up to date). Otherwise it polls signal-cli first (debounced to once every 30 seconds) and includes a `_warning` suggesting `signal-mcp install-service`. `list_conversations` is a pure store read — fast, no polling.

The daemon starts automatically on first use. Attachments are saved to `~/Downloads/signal-attachments/`.

## signal-cli Coverage

signal-mcp wraps the [signal-cli JSON-RPC daemon](https://github.com/AsamK/signal-cli/blob/master/man/signal-cli.1.adoc). Here's what is and isn't covered:

### Covered (82 tools)

| signal-cli command | signal-mcp tool |
|---|---|
| `send` | `send_message`, `send_group_message`, `send_note_to_self`, `send_attachment`, `send_group_attachment`, `send_sticker`, `send_group_sticker` |
| `receive` | `receive_messages` (streaming), `get_unread` |
| `listContacts` | `list_contacts`, `find_contact` (`all_recipients` also returns non-contacts, e.g. other group members) |
| `listGroups` | `list_groups` |
| `listDevices` | `list_devices` |
| `listIdentities` | `list_identities` |
| `listStickerPacks` | `list_sticker_packs` |
| `getUserStatus` | `get_user_status` |
| `getAttachment` | `get_attachment`, `list_attachments` |
| `getAvatar` | `get_avatar` |
| `block` / `unblock` | `block_contact` / `unblock_contact` |
| `removeContact` | `remove_contact` |
| `updateContact` | `update_contact` |
| `trust` | `trust_identity` |
| `joinGroup` | `join_group` |
| `quitGroup` | `leave_group` |
| `updateGroup` | `update_group`, `create_group` |
| `addDevice` / `removeDevice` / `updateDevice` | `add_device` / `remove_device` / `update_device` |
| `sendReaction` | `react_to_message` |
| `sendTyping` | `set_typing` |
| `sendReceipt` | `send_read_receipt` |
| `sendSyncRequest` | `send_sync_request` |
| `sendContacts` | `send_contacts_sync` |
| `sendAdminDelete` | `admin_delete_message` |
| `sendPinMessage` / `sendUnpinMessage` | `pin_message` / `unpin_message` |
| `sendPollCreate` / `sendPollVote` / `sendPollTerminate` | `create_poll` / `vote_poll` / `terminate_poll` |
| `sendStory` | `send_story` |
| `terminateGroup` | `terminate_group` |
| `sendMessageRequestResponse` | `send_message_request_response` |
| `remoteDelete` | `delete_message`, `delete_group_message` |
| `editMessage` | `edit_message` |
| `updateProfile` | `update_profile` |
| `updateConfiguration` | `update_configuration` |
| `addStickerPack` | `add_sticker_pack` |
| `getSticker` | `get_sticker` |
| `uploadStickerPack` | `upload_sticker_pack` |
| `listAccounts` | `list_accounts` |
| `updateAccount` | `update_account` |
| `setPin` / `removePin` | `set_pin` / `remove_pin` |
| `startChangeNumber` / `finishChangeNumber` | `start_change_number` / `finish_change_number` |
| `submitRateLimitChallenge` | `submit_rate_limit_challenge` |

Plus tools with no direct signal-cli equivalent: `get_conversation`, `search_messages`, `list_conversations`, `store_stats`, `import_desktop`, `sync_desktop`, `export_messages`, `mark_as_unread`, `clear_local_store`, `delete_local_messages`, `prune_store`, `status`, and the scheduling tools.

### Not covered

These commands are deliberately excluded — either not feasible to implement as MCP tools, or consciously left out (see the reason for each):

| signal-cli command | Why |
|---|---|
| `acceptCall` / `hangupCall` / `rejectCall` / `startCall` / `listCalls` | Voice/video calls require WebRTC and an active media stack — not feasible via MCP |
| `register` / `verify` / `link` / `unregister` | One-time account setup; must be done before installing signal-mcp |
| `deleteLocalAccountData` | Irreversibly destroys all local Signal data; too destructive to expose |
| `sendPaymentNotification` | Only forwards a MobileCoin receipt produced by an external wallet; signal-mcp cannot create or verify one |

## Development

```bash
git clone https://github.com/googlarz/signal-mcp
cd signal-mcp
uv sync --dev
uv run pytest
uv run pytest --cov --cov-report=term-missing
```

All tests are fully mocked — no signal-cli installation or Signal account required to run them.

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to add new tools.

## License

MIT — see [LICENSE](LICENSE).

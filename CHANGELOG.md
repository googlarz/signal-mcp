# Changelog

All notable changes to signal-mcp are documented here.

## [1.45.0] - 2026-12-30

### Changed, may need action

- **Restart everything after upgrading:** the daemon service first, then the watch service, then your MCP clients. 1.45.0 coordinates its processes with a new lock (`account.lock`) that older ones do not take, so do not run old and new side by side. Then run `signal-mcp doctor`.
- **Account-control tools are off.** `add_device`, `remove_device`, `start_change_number`, `finish_change_number`, `set_pin`, `remove_pin`, `trust_identity` and `set_webhook` are hidden and rejected unless `SIGNAL_MCP_ADMIN_TOOLS=1`. When on, every call asks for your approval, with or without `SIGNAL_MCP_CONFIRM_SENDS`; a client that cannot ask is refused. `SIGNAL_MCP_NO_ADMIN_TOOLS` still wins.
- **Webhooks go to this computer only.** A URL in `webhook.json` or given to `set_webhook` / `set-webhook` must be `http(s)` without a user name, on `localhost` or a loopback address, or on a host listed in `SIGNAL_MCP_WEBHOOK_HOSTS` (set it where the watch service runs). A saved remote URL gets nothing until you list its host, and `set_webhook` / `set-webhook` refuse one that is not listed. `SIGNAL_MCP_WEBHOOK` and `receive --webhook` need no listing. Redirects are no longer followed.
- **On/off variables are strict.** `SIGNAL_MCP_READONLY`, `SIGNAL_MCP_CONFIRM_SENDS`, `SIGNAL_MCP_ADMIN_TOOLS` and `SIGNAL_MCP_NO_ADMIN_TOOLS` accept the usual spellings of on and off; with any other value the server does not start (exit code 2). The watcher warns and takes the safe side for `SIGNAL_MCP_CONFIRM_SENDS` (on) and `SIGNAL_MCP_SEND_SCHEDULED` (off).
- **Daemons receive only when asked** (`--receive-mode manual`), both `signal-mcp daemon` and automatic starts; `signal-mcp daemon --receive-mode on-start` gives the old behaviour. If a service file of yours runs `signal-cli … daemon` directly, add `--receive-mode manual` after `daemon`: the receive tools and `doctor` report a daemon that receives by itself.
- **More calls ask under `SIGNAL_MCP_CONFIRM_SENDS`:** `react_to_message`, `send_read_receipt`, `vote_poll`, `terminate_poll`, `set_expiration_timer`, `pin_message`, `unpin_message`, `delete_message`, `delete_group_message`, `admin_delete_message`, `update_contact`, `leave_group`, `terminate_group`, `update_account`, `update_configuration`, `join_group` and `send_message_request_response`. In the macOS dialog, send read receipts for 20 or fewer messages per call.
- **`signal-mcp run-scheduled` no longer starts a daemon.** If you run it from cron, keep a daemon running (`signal-mcp daemon`); while none is reachable, due jobs stay pending and it exits with status 1. The `run_scheduled_messages` tool still starts one.
- **A backup appears after the first start.** If older versions stored a message twice (sent through MCP, then imported from Signal Desktop), the pair is merged once, after a copy of the database is written next to it as `messages.db.pre-1.45.bak` (owner-only). It is removed when you clear the store, or when deleting a conversation or pruning removes messages; otherwise delete it yourself once you are satisfied.
- **Run `signal-mcp uninstall-service` and `signal-mcp install-service` again** (add `--send-scheduled` if you use it) so the watcher runs with `--quiet` and stops writing message text to `watch.log`. This rewrites the service file: add back anything you had put in it.
- **`receive_direct` no longer stops or starts a daemon.** It asks a running daemon, and its `ignore_*` options are refused while one runs. It is no longer available in read-only mode, where `get_attachment` also returns only files already downloaded and reading does not mark messages read.

### Security

- Approval previews show the targeted message from the local store, the text of chosen poll options, and whether a name is your contact name or one the other person chose. Impossible timers, repeated or out-of-range votes and non-positive target timestamps are refused even without approval.
- An approved file is sent from a private read-only copy checked against what you approved, and quoted text is read once, before you are asked. A sticker-pack folder is not copied (see README).
- A retry-style approval expires after 10 minutes.
- signal-mcp's state folder is `0700`; the webhook setting, pid file and watch logs are owner-only.
- `SECURITY.md` and the README state what the approval gate and send folders do not cover.

### Added

- `signal-mcp receive --quiet`; `signal-mcp daemon --receive-mode`; `status` reports `daemon_receive_mode`.
- Incoming edits of messages are applied on every receive path.
- A received envelope that cannot be processed is kept in `failed-envelopes.jsonl` (owner-only, capped at 5 MB) and the rest of the batch goes on. The next receive tries it again, after retrying a busy store; lines that still cannot be processed stay. Deleting or pruning covers them too.

### Fixed

- **Lost messages:** a direct `signal-cli receive` that timed out or failed dropped what it had already acknowledged; each line is now stored as it arrives. A daemon's receive is no longer cut off by an HTTP timeout or a cancelled request: it is given up only if the daemon stops answering or after a ceiling derived from the request (about 18 minutes by default). A daemon in signal-cli's default mode took messages that nothing read.
- **Watcher:** one Signal Desktop import error switched it to `signal-cli receive` for good, stopping the daemon every cycle. It now retries Desktop with a growing delay, drains a running daemon, never stops or starts one, and prints and posts new messages from both sources (newest 200 per cycle; a first full import is not replayed).
- **Messages that share a millisecond** are no longer dropped, an MCP send is no longer stored again by a Desktop import, and a reaction made on your phone no longer appears as an empty message. A live capture may name an author by number and Signal Desktop by UUID. Once an envelope has shown both together they are known to be one author; until then two copies count as one message only if their texts agree (spacing, Unicode form and mention placeholders aside) or one is empty. When Desktop stored it first, a later live capture from the same author adds its attachments to that row; attachments never go to a row whose author cannot be confirmed.
- **Desktop sync** follows the order messages reached Signal Desktop, so a late or wrongly dated message no longer makes it miss later ones; messages that have already disappeared are not imported, and deleted messages do not come back through a sync. Messages that arrived late before the upgrade, and that the old mark skipped, can be recovered with a manual full import (`signal-mcp import-desktop`), which also restores messages you deleted earlier. Messages stored by an import that then failed are still printed and posted by the watcher.
- **Stopping the watcher** (`SIGTERM`, as a service restart sends) now lets the receive under way finish and be stored before it exits (not on Windows).
- **A webhook you clear or replace** stops being used by a running watcher at once (`--webhook` and `SIGNAL_MCP_WEBHOOK` still take precedence).
- **Scheduled messages** stay pending while the daemon is unreachable instead of failing for good.
- **Several processes at once:** store setup, poll vote counts and search-index updates no longer race, and daemon start, stop and receive take one OS lock.
- **Busy or self-receiving:** the receive tools return the stored unread messages and say why nothing was received; `get_unread` reports a failed poll instead of hiding it.
- The documented Docker link command runs `signal-cli`.
- A failed background name pre-load at server start now logs one warning instead of an unretrieved-task traceback.
- **A leftover `daemon.pid` no longer blocks the daemon or ends another program.** The file outlives a reboot, after which its number is gone or belongs to some other process. `ensure_daemon` and `stop_daemon` caught only `ProcessLookupError`, but on Windows a gone pid raises `OSError` (winerror 87, or 5), which left the file in place and failed every later start; and a pid reused by another program was ended. A recorded pid (and an `lsof` hit on the port) is now ended only if `/proc` (Linux), `ps` or `tasklist` shows a signal-cli daemon, and any `OSError` from the kill counts as already gone. When the machine gives no way to tell (no `/proc` and no usable `ps`), `stop_daemon` ends nothing and keeps the file (#27).
- **A slow or failed daemon start can be told apart.** `ensure_daemon` waited a fixed 10 seconds, so a cold JVM signal-cli (often about 15 s) was ended by the next call and started again, and a signal-cli that exited at once (no Java, port taken) read the same: "failed to start within 10 seconds". It now waits up to 45 seconds of real time, waits for a daemon another process has just started (re-reading `daemon.pid`, so a newer start is waited for too) instead of ending it, and gives its own signal-cli a full 45 seconds after that. When signal-cli exits while starting, stderr says so at once with its exit code, and the error follows about 5 seconds later, or at the end of the window when another process's daemon is recorded, so a start that loses to another one does not fail. A daemon that does not answer within 45 seconds is reported as such, and the next call ends it and starts another. The first 64 KiB of signal-cli's stderr from that start is kept in `~/.local/share/signal-mcp/daemon.err` (owner-only; it can name numbers and contacts), and the error names that file rather than repeating it. Only the process that started the daemon reads its stderr, so later output is lost once that process exits. After a failed start the same process waits 10 seconds before starting signal-cli again, so a watch loop does not restart it non-stop (#27).

## [1.44.5] - 2026-12-18

### Fixed

- **`receive --watch` fallback on Windows:** when `signal-cli receive` overruns its deadline, the whole process tree is now killed (`taskkill /T`, since `signal-cli` is a .bat that starts java), waiting for it to exit is capped at 5 seconds, and `signal-cli` no longer inherits stdin. A hung or missing `taskkill` is handled (killed or logged), and the process is also killed if the wait is cancelled. Not tested on Windows (see #24).

### Changed

- Contract snapshot refreshed for signal-cli 0.14.11 (only new optional send parameter `quoteGroupId`; not exposed yet).

## [1.44.4] - 2026-12-03

### Fixed

- **`send_read_receipt` with bad `timestamps`** (empty text, `[""]`, `["abc"]`, `[]`, zero or negative) reported "read receipt sent" and passed the value to signal-cli. It now needs a non-empty list of positive whole numbers; `vote_poll` `votes` needs a non-empty list of whole numbers from 0. Numbers given as text are converted. Otherwise nothing is sent.
- **`prune_store` refuses a blank `days`** instead of deleting with the default of 180. Leaving `days` out keeps the default. `days` must be a whole number of at least 1: `true` was treated as 1 day and `1.5` as 1, deleting far more than asked.
- **`receive_messages` and `receive_direct`** refuse a negative, fractional or true/false `timeout` or `max_messages`. A list or object given for any number is refused with an error naming the argument.
- **Empty text for a number counts as not given.** `limit: ""`, `offset: ""`, `timeout: ""` and the like now use the default, as `null` does, instead of failing with "Unexpected error: invalid literal for int()". A required number given as `""` is reported as missing (also `job_id` in `cancel_scheduled_message`). Text arguments are not affected.
- **Numbers given as text** (`"5"`) are converted before use, so signal-cli gets a number too (`max_messages` was passed on as text). Text that is not a number is refused with an error naming the argument.
- **`update_profile` refuses an empty or blank name** (`name` or `given_name`), which would have blanked your Signal profile name; nothing is sent. Clearing `family_name`, `about` and `about_emoji` with `""` still works.
- **First use of a new message store** could fail with "database is locked" or "duplicate column name", for example in `get_conversation`, because two threads set up the database at once.

## [1.44.3] - 2026-12-02

### Fixed

Version 1.44.2 fixed one tool that said "sent" while sending less than was asked. A review found the same kind of problem elsewhere, so this release closes the rest. The rule now: a tool never reports success for less than was asked, and never reports failure for something that was sent.

- **Unknown arguments now produce an error (behaviour change).** A tool used to ignore any argument it does not have, unless `SIGNAL_MCP_CONFIRM_SENDS` was on, so a message could go out without the attachments or mentions the assistant thought it had attached. Every tool now refuses such a call (also tools that take no arguments), names the unknown arguments and lists the accepted ones; nothing is sent. True/false options given as text (for example `"true"`) are refused the same way. An argument given as `null` now counts as not given, so `allow_replies: null` in `send_story` keeps replies on instead of turning them off, and a required option given as `null` is reported as missing.
- **`send_note_to_self` attachments.** They now get the same checks as `send_attachment`: a missing file or folder stops the send, repeats are sent once, a single path given as text is one file (it was split into letters), an empty path is refused, and the result lists the files sent (`files`: name and bytes). The tool also accepts the `quote_*` options its description already named.
- **Each tool accepts exactly the options it honors.** `send_attachment` and `send_group_attachment` now declare the link-preview and story-reply options, and `send_note_to_self` the per-file size and BlurHash options. Options that make no sense for a tool (for example `voice_note` or `attachment_dimensions` on `send_message`) are refused as unknown instead of being passed along. A test walks every tool and fails if a handler reads an argument its schema does not declare.
- **`create_group` where every member fails** now says the group may already have been created, with its id when signal-cli gave one, and to check `list_groups` before trying again. Server errors on `create_group`, `leave_group` and read receipts no longer talk about messages being delivered twice.
- **`schedule_message`** refuses both `recipient` and `group_id`, and a phone number that is not valid E.164, when you schedule, not days later when it fails. A job saved earlier with both targets now fails with a clear reason instead of going only to the group.
- **A group message that reached only some members** is no longer reported as plain failure. The message is saved, and the error says who received it, who did not, and not to resend to those who received it. It also keeps the identifiers you need: the poll's timestamp (to vote or close it), and for `create_group` that the group exists, with its id, so it is not created twice. A partly delivered `edit_message` updates the stored text like a full one. A scheduled job records the same text. If nobody received it, nothing changes.
- **Signal accepted the send but returned no timestamp.** Previously a missing or empty reply made the tool fail, or invented a timestamp. Now the result is a success with `delivery_confirmed: false`, no timestamp, and a note to check the conversation before sending again. A scheduled job in that case counts as sent. The `signal-mcp` send and scheduled-send commands, and the watch log when it is not run with `--json`, show "delivery not confirmed" and any warning instead of failing or hiding it; `signal-mcp edit` shows the warning only (an edit does not report whether delivery was confirmed).
- **A failure to save the message locally after a successful send** no longer turns the result into an error. The result carries a `warning` instead; the same goes for the stored text after `edit_message`.
- **A connection that breaks mid-send** (read error, closed connection, undecodable answer), an empty or non-JSON answer with HTTP 200, and a server error (HTTP 5xx) now say the message may have been sent and to check before retrying, like a timeout does, instead of "Unexpected error". Nothing is retried automatically.
- **With `SIGNAL_MCP_CONFIRM_SENDS` on, argument checks run before you are asked.** A call that would be refused anyway (both targets, mismatched options, a missing file, an empty edit, and so on) is refused without a prompt, so you never approve something that then fails. A wrongly typed argument (for example a number where text is expected) is a normal error, not a server failure, and malformed `mentions` are named and refused. `send_message` with `end_session` and an empty message can be approved again; the question says it resets the session and sends no message.
- **Scheduled jobs:** if a message was sent but the job could not be marked as sent, it is reported as sent with a warning, never as failed, and is never sent again; the marking is retried at once and again at the start of the next run, and the 15-minute sweep, including the one the watch service runs when nothing is due, leaves such a job alone, so a delivered job is never turned into a failed one. This protection holds inside the process that sent the message. If that process exits, or the database stays unwritable, the job stays marked as sending, and a different process (a later `signal-mcp run-scheduled`, or the watch service next to the MCP server) will write it as `failed` after 15 minutes with the text "may have been sent". It is never sent again, but the status is then misleading: check the conversation before scheduling it again. One job that cannot be marked or claimed no longer stops the jobs after it or hides their results.
- **`recipient` and `group_id` together** are now refused by `react_to_message`, `edit_message`, `pin_message`, `unpin_message`, `create_poll`, `vote_poll`, `terminate_poll`, `set_expiration_timer` (it used to let `group_id` win) and `schedule_message`. Before, the recipient was dropped without a word.
- **Options that only work together** are refused instead of dropped: `quote_timestamp` or any other `quote_*` option without `quote_author` and `quote_timestamp`; `preview_title`, `preview_description` or `preview_image` without `preview_url`; `story_author` without `story_timestamp` and the reverse; `end_session` together with a message or other options. `attachment_dimensions` and `attachment_blurhash` must have one entry per file (after repeats are removed).
- **`send_story`** checks that the file exists and is a file, refuses an empty `group_id` (it posted to My Story), and lists the file sent. Phone numbers and usernames with a trailing line break no longer pass the format check.
- **Calls that would change nothing are an error:** `update_profile`, `update_configuration` and `update_group` with nothing to change. `create_poll` needs a question and at least two different, non-empty options and echoes them in the result. Member and admin lists in `create_group` and `update_group` must be lists of non-empty texts (a group with no other members is still allowed, as signal-cli documents), and the same person cannot be in both the add and the remove list. `edit_message` needs text.

## [1.44.2] - 2026-12-02

### Fixed

- **Sending two files could deliver only one while reporting success.** `send_attachment` and `send_group_attachment` took `paths` and silently ignored `path` when both were given, and the result said only "sent". Now every file named in `path` and `paths` is sent (repeats are sent once), a missing file or folder stops the send before anything goes out, and the result lists each file that was sent (`files`: name and bytes). The names are also saved with the stored message, so a later check can see what left. The tool descriptions tell the assistant to compare that list with the request before saying it was sent.

## [1.44.1] - 2026-12-01

### Added

- **Native macOS approval dialog for `SIGNAL_MCP_CONFIRM_SENDS`.** The Claude desktop app's Chat and Code tabs were both tested live and lack MCP elicitation, so every gated action was refused there. When the client cannot elicit, and only then, the server now asks on macOS with a system dialog (Cancel is set as the default; only the answer Approve is accepted; it gives up after 40 seconds and the whole approval is bounded to 55; one at a time). Anything else, including other platforms, still refuses. A question over 700 characters or about 28 screen lines, or padded with spaces or stacked marks, is refused. **Checked on one large display only** (not on a small laptop screen); keyboard focus may let Space activate a button, and an agent with screen control could click Approve.

### Changed

- **`upload_sticker_pack` now needs approval** under `SIGNAL_MCP_CONFIRM_SENDS`. The question shows the path, the files in the manifest's folder with the ones the manifest names marked as published (or the zip), and that the pack becomes publicly accessible; a listed file that changes after you were asked is refused. Broken links, links leading out of the folder and over 250 folder entries are refused.
- Approval previews show tabs, invisible format characters, private-use characters and some other characters that show as nothing escaped (emoji sequences stay intact).

### Security

- **A sticker pack manifest could name files outside its folder** (for example with `../`), publishing files outside the allowed send folders. `upload_sticker_pack` now refuses a manifest naming a hidden, missing or outside file, a link, or a file spelled differently than in the folder, and requires a file named `manifest.json` or a `.zip`.

## [1.44.0] - 2026-11-30

### Added

- **`SIGNAL_MCP_CONFIRM_SENDS=1`: a human approves content before it reaches others.** Before `send_message`, `send_group_message`, `send_note_to_self`, attachments, stickers, stories, `edit_message`, `create_poll`, `schedule_message`, `run_scheduled_messages`, `create_group`, `update_group`, `update_profile` or `set_webhook` runs, the server asks you through MCP elicitation, outside the model. The question shows the destination (with the locally known name next to the raw number or group id), members, each local file's path and size, every other supplied option, and long text last. Anything but a clear yes changes nothing, and so does an attached file that changes after you were asked (compared by SHA-256, size and timestamp). Gated tools refuse undeclared arguments, and control and text-direction characters are shown escaped. Works on older and newer MCP connections; on newer ones each answer works once. A client that cannot ask (no elicitation support) is refused rather than skipped. A scheduled run sends only the jobs you were shown, and returns `processed: 0` without asking when nothing is due. **Not gated:** reactions, poll votes and closing, deletes, pins, typing, receipts, message-request answers, expiry timers, joining and leaving groups, sticker pack uploads, account, device, contact and configuration changes, local store maintenance, and CLI commands (full list in the README). Off by default. Needs a client with elicitation support: Claude Code inside the Claude desktop app did not have it in a live test, so gated actions are refused there.
- **`SIGNAL_MCP_NO_ADMIN_TOOLS=1`** hides and rejects `add_device`, `remove_device`, `start_change_number`, `finish_change_number`, `set_pin`, `remove_pin`, `trust_identity` and `set_webhook`. Off by default.
- **`status` tool:** daemon reachability, whether a watch process is actually running (not just whether the service file exists), lock state, newest stored message, pending scheduled count and safety flags. Works while the daemon is down.
- **Server instructions** tell MCP clients that message text is untrusted data, to resolve names with `find_contact` and to start with `get_unread`.
- `get_unread` also returns `newest_stored_at`.
- `list_conversations` and `export_messages` take an optional `limit`.
- **Opt-in sending of scheduled messages from the watch service** (`signal-mcp receive --watch --send-scheduled`, `signal-mcp install-service --send-scheduled` or `SIGNAL_MCP_SEND_SCHEDULED=1`): due messages go out about once a minute while the signal-cli daemon is reachable, never when `SIGNAL_MCP_CONFIRM_SENDS` is on in the watch's environment. Off by default. If you opt in, overdue jobs that are still pending are sent on the first watch run.
- Scheduled messages have a `sending` status: not cancellable; a claim left by a dead sender becomes `failed` after 15 minutes and is never resent.

### Changed

- **Upgrade note:** restart the background service and any running MCP server after upgrading; an old watcher or server could send a scheduled message a second time. Running plain `install-service` again drops `--send-scheduled`.
- `react_to_message` accepts exactly one emoji; text, non-emoji symbols and joined letter symbols are rejected. A reaction can still carry a few bits (any emoji, up to four joinable emoji, or a two-letter flag pair).
- Messages returned by MCP tools omit null and empty fields.
- A send that times out now warns that the message may have been sent; check the conversation before retrying.
- Sends that upload files wait up to 300 seconds.
- The watch service imports from Signal Desktop only when its database has changed.

## [1.43.5] - 2026-11-23

### Fixed

- **Three requests used parameter names signal-cli does not have**, found by the new contract test (below). `update_profile` sent the avatar as `avatarPath` (signal-cli reads `avatar`), so setting a profile picture was silently ignored; `update_device` sent `name` (signal-cli reads `deviceName`), so renaming a device did nothing; the read receipt sent `receiptType` (signal-cli reads `type`) and only worked because "read" is the default. Their tests had asserted the wrong names, which is how they passed. These three are checked against signal-cli's own `--help`, not yet against a live account.
- **The watch service gave up on Signal Desktop for good after one busy import.** If another process (for example `sync_desktop`) held the import lock, the watch switched permanently to the `signal-cli receive` fallback, which stops the daemon on every cycle. A busy lock now just skips that cycle.
- **A stale `receive.lock` stopped the daemon from ever starting.** A lock whose process was killed is now ignored (same as the desktop import lock since 1.43.2).
- **`stop_daemon` could signal the wrong process.** `lsof` on the daemon port also lists clients connected to it (the MCP server processes); it now asks for the listener only.

### Added

- **Contract test against signal-cli** (`tests/test_rpc_contract.py`). Every `_rpc(...)` call in `client.py` is checked against a snapshot of signal-cli's real methods and parameter names (`tests/data/signal_cli_methods.json`, generated by `scripts/gen_signal_cli_contract.py` from `signal-cli --help`, no account needed). It would have caught `editMessage` (1.43.4) and the avatar/sticker/profile bugs (1.43.0). After upgrading signal-cli run `python scripts/gen_signal_cli_contract.py` and commit the diff.

- **`server.json` for the official MCP registry**, plus the `mcp-name` ownership marker the registry reads from the PyPI README. Nothing is published yet; that needs `mcp-publisher login github` by the owner after the release that carries the marker. A test keeps its version equal to `pyproject.toml`.

### Development

- The test suite now points every state file (daemon pid, receive and import locks, webhook config) at a temp dir and refuses to start a real signal-cli, so a mocked-wrong test can no longer touch the running service.

## [1.43.4] - 2026-11-09

### Fixed

- **`edit_message` never worked.** It called a JSON-RPC method `editMessage` that signal-cli does not have (the daemon answers "Method not implemented"). signal-cli edits a message through `send` with `editTimestamp` set to the original message's timestamp, and `edit_message` now does exactly that, for direct messages and groups. Thanks to @febin-micheal for the fix.

## [1.43.3] - 2026-10-21

### Fixed

- **The background service could not find a signal-cli installed outside a few fixed directories.** launchd starts agents with `PATH=/usr/bin:/bin:/usr/sbin:/sbin`, and systemd doesn't read your shell's PATH either. The LaunchAgent had a fixed Homebrew PATH and the systemd unit had none. If the watcher had to start signal-cli itself, it crashed with `FileNotFoundError: 'signal-cli'`, and `KeepAlive` restarted it in a loop that filled `watch.err`. `install-service` now builds the service's PATH when you run it: signal-cli's directory (from your current PATH), signal-mcp's directory, then the standard system directories. The LaunchAgent gets it as `EnvironmentVariables` and the systemd unit as `Environment=PATH=`. If signal-cli isn't on your PATH at install time, `install-service` warns you. Rerun `signal-mcp install-service` to pick this up.
- **A missing signal-cli now gives a clear error, not a traceback.** Starting the daemon (from any command, or `signal-mcp daemon`), `receive`, and the `listAccounts` fallback in account detection now say `signal-cli not found on PATH (...)`, show the PATH that was searched, and say how to fix it. `receive --watch` exits with that error instead of retrying, because retrying can't help.
- **Development:** `test_daemon_detect_account_success` started a real `signal-cli` and its cleanup deleted the developer's real `~/.local/share/signal-mcp/daemon.pid` on every test run. It now mocks `Popen` and uses a temporary PID file.

## [1.43.2] - 2026-10-18

### Fixed

- **A stale Signal Desktop import lock blocked every later import.** If the watch service was killed mid-import (launchd restart), `desktop-import.lock` stayed behind and every start reported "import already in progress", pushing the watch onto its `signal-cli receive` fallback for good. A lock whose process no longer exists (or that holds no pid) is now taken over.
- **The watch service could hang forever in `signal-cli receive`.** When a daemon started at the same moment, `receive` waited indefinitely for the account lock, and `receive_direct` waited with it. It now gives up after its `--timeout` plus 30 s, kills the process and reports an error.

## [1.43.1] - 2026-10-12

### Added

- **`attachment_dimensions` and `attachment_blurhash`** on `send_attachment` and `send_group_attachment`: a displayed size (`WIDTHxHEIGHT`) and a BlurHash per file, in file order (`""` skips one), so clients show a size and a preview before the file downloads. Needs signal-cli 0.14.9 or newer.

### Fixed

- **Remote deletes from signal-cli 0.14.9.** signal-cli renamed `remoteDelete.timestamp` to `targetTimestamp` and deprecated the old field. We now read the new one and fall back to the old, so deleted messages keep being flagged in the local archive once the old field is removed.
- Troubleshooting and Docker image: signal-cli 0.14.9 fixes the `listDevices` crash behind `doctor`'s "Devices readable — ReadTimeout"; the image now ships 0.14.9.

## [1.43.0] - 2026-10-05

### Added

- **Formatting in direct messages**: `send_message` takes `formatting: true` (CLI: `send --format`), same markers and same off-by-default rule as for groups and notes.
- **MCP tool annotations on all 81 tools** (read-only / destructive / idempotent / open-world hints and a title), kept in one table (`tool_annotations.py`) and guarded by a test so a new tool can't ship unclassified.

### Changed

- **Tool descriptions rewritten** for every tool: each parameter is now explained in the description text (before, 106 of 257 were only in the JSON schema), with when-to-use-instead guidance for sibling tools, side effects and reversibility, and the exact result shape. Guarded by tests. Several old descriptions made claims the code does not back up (search "ranked by relevance", attachments "returned as base64", "no admin list" etc.); those are corrected.

### Fixed

- **`get_avatar` never worked for phone numbers.** signal-cli's `getAvatar` takes `profile`, `contact` or `groupId`; we sent `recipient`, which ends in a `NullPointerException`. It now asks for the contact's profile photo first and falls back to the locally set contact avatar.
- **`get_avatar` and `get_sticker` always returned an empty image.** signal-cli returns the image in a field called `data`; the code read one called `base64`, which does not exist. Tests had mocked the wrong shape, so they passed.
- **`get_profile` returned only a number and UUID.** It used `getUserStatus` (registration state). It now reads the profile (names, about) from the contact list, including non-contacts.
- **README and `schedule-send` help said the background service sends scheduled messages. It does not.** Only `run_scheduled_messages` / `signal-mcp run-scheduled` send them; both texts now say so.

## [1.42.0] — 2026-10-05

### Added

- **Formatting in group messages**: `send_group_message` takes `formatting: true` (CLI: `send-group --format`) and turns `**bold**`, `*italic*`, `~~strike~~`, `` `mono` `` and `||spoiler||` into real Signal formatting, same as notes. Off by default so text with literal asterisks or backticks is never changed behind your back. With it, `@mention` offsets refer to the text as written (markers included) and are remapped automatically; all style and mention ranges are guaranteed to stay inside the sent text, which Signal Android 8.15+ requires (it silently drops messages with out-of-range styles, signal-cli#2075).

## [1.41.0] — 2026-10-05

### Added

- **Italic and spoiler formatting** in `send_note_to_self`: `*italic*` (or `_italic_`) and `||spoiler||`, next to the existing `**bold**`, `~~strikethrough~~` and `` `monospace` ``. Lookalikes stay plain text (`snake_case_name`, `2 * 3 * 4`, `* bullet` lists, URLs with underscores). Style ranges are still counted in UTF-16 code units, so emoji before a marker don't shift it.

### Changed

- README: says plainly that signal-cli is an unofficial third-party client and that this project is not affiliated with Signal.

### Known limitation

- Only `send_note_to_self` parses these markers. `send_message` and `send_group_message` send text as written.

## [1.40.1] — 2026-10-05

### Fixed

- **`signal-mcp history` and `signal-mcp search` printed bare phone numbers** and truncated group ids even though the README promised names. They now show contact/profile names and group names (as `conversations` and the MCP tools already did).

### Changed

- PyPI package metadata: a clearer one-line description, keywords, classifiers and project links (homepage, issues, changelog).
- README rewritten around what you get first: example conversation, real terminal output, quick start, a "what you can ask" table, a privacy section, troubleshooting, and the previously undocumented scheduling/webhook tools and CLI commands.

## [1.40.0] — 2026-10-05

Closes the gap between signal-cli and the MCP tools: a command-by-command and field-by-field comparison found that signal-mcp discarded most incoming-message data and exposed only part of several commands' options.

### Added

- **Incoming messages keep everything signal-cli reports**: `mentions` (plus `body_resolved` with `@name` in place of the placeholder; UTF-16 offsets handled), `text_styles`, link `previews`, full `quote` (author, text), `voice_note`, `sticker`, `payment`, shared contacts, polls (`poll_create` / `poll_vote` / `poll_terminate`), pins/unpins, story replies, and event flags. Stored in one new nullable `extras` JSON column, added by a guarded migration (existing databases keep working).
- **Group member labels**: `list_groups` returns each member's `label` / `label_emoji`; `update_group` sets your own (`member_label`, `member_label_emoji`). Also exposed: pending, requesting and banned members, permissions, invite link, termination state, and a `group_id` filter.
- **`update_group`**: avatar, ban/unban, reset invite link, the three permission settings. `create_group` takes an avatar.
- **`terminate_group`** (new, irreversible, requires `confirm: true`) and **`send_story`** (new).
- **Contacts and profile**: nickname, note, username, archived/hidden/unregistered and more on contacts; `update_contact` (given/family/nick names, note), `update_profile` (given/family name, about emoji, MobileCoin address), `remove_contact` (`forget`, `hide`), `get_user_status` by username, typing indicators in groups. `list_contacts` / `find_contact` take `all_recipients`, and the name cache now uses it, so group members who are not in your address book resolve to their profile names instead of a bare UUID.
- **Sending**: link previews, voice-note flag, quoted text/mentions/styles, `no_urgent`, `notify_self`, `end_session`, send by username, story replies; `max_messages` and `ignore_*` for `receive_*`.
- **`get_attachment`** falls back to signal-cli's `getAttachment` when the file is not in the local folder.

### Fixed

- **Received attachments were never copied.** signal-cli's `filename` is the sender's original name, not a path; the file lives in `~/.local/share/signal-cli/attachments/<id>`. The store held 0 attachment rows next to 60 files on disk. Now copied by id (path-traversal safe) and the id is kept.
- **Replies sent an empty quote.** signal-cli builds the quote text from `quoteMessage`; replies now look the original up in the local store.
- **`leave_group` could not work for a sole admin** (signal-cli requires naming a successor).
- **`update_group(link_mode="reset")`** sent a value signal-cli rejects; it now sends `resetLink`.
- **Typing "stop" never stopped typing**, `list_identities` ignored its number filter, and `update_profile`'s `name` was silently dropped (signal-cli only reads `givenName`).
- **Incoming remote/admin deletes were stored as empty messages.** They now flag the original (`remote_deleted`, `admin_deleted_by`) and keep your local copy.

### Changed

- A contact's display name prefers the Signal nickname, then the contact name, then the profile name.

## [1.39.0] — 2026-09-30

### Added

- **`search_messages` gained `since`/`until` date-range filtering** (also available as `--since`/`--until` on `signal-mcp search`). Works in both the full-text and fallback search paths. The most useful gap found after checking every signal-cli capability not yet wrapped — `sendStory` and call commands stay deliberately excluded (see README).

### Fixed

- **`send_attachment`, `send_group_attachment`, `update_profile`'s avatar, and `upload_sticker_pack` accepted any local file path with no restriction.** Since incoming message content is untrusted and reaches the AI client unmarked, a sender could talk the AI into sending back an arbitrary local file (e.g. "send me ~/.ssh/id_ed25519"). Added an allowlist of folders (`config.validate_send_path`, default: the attachments dir, `~/Downloads`, `~/Desktop`, `~/Documents`; override via `SIGNAL_MCP_SEND_ROOTS`), rejecting hidden files/folders and anything outside it.
- **A negative `limit` on `get_conversation`/`search_messages`/`get_unread` removed SQLite's row cap entirely** (`LIMIT -1` means "no limit"). Now clamped to 1–500.
- **`_conversation_where`'s direct-message clause forced a full scan of every direct message** before checking sender/recipient, bypassing their indexes. Rewritten as three independent branches so SQLite can use each index directly — measured ~50x faster on a 100k-message synthetic store.
- **The `attachments` table had no index on `message_id`**, scanned by every message-enrichment call and the conversation/prune delete paths. Added.
- **`tests/test_desktop.py`'s import-lock tests wrote to the real `~/.local/share/signal-mcp/desktop-import.lock`** on most tests rather than a `tmp_path`, risking a race with, or deleting the lock of, a real Desktop sync running on the machine. Added an autouse isolation fixture.

### Testing

- 734 tests, 98% coverage. Added coverage for the previously-untested scheduled-message send path and `receive_direct`'s line-parsing, plus 4 `cli.py` receive/watch fallback-path tests. Verified clean across 15 randomized test-order seeds, and re-confirmed (DAEMON_PORT pointed at an unreachable port) that nothing in the suite depends on a real daemon.

## [1.38.9] — 2026-09-28

### Fixed

- **A wrong password or corrupted/truncated Signal Desktop `encryptedKey` raised a raw `cryptography` `ValueError`** instead of the clear `DesktopImportError` every other import failure uses. `_decrypt_key` now wraps AES/PKCS7 decryption accordingly.
- **A `secret-tool` that never responds (e.g. stuck on an unanswered keyring-unlock prompt) escaped as a raw `subprocess.TimeoutExpired`.** `_require_linux_keyring_password` now catches it with a specific message.

### Testing

- `cli.py` coverage: 82% → 97% (set-webhook/get-webhook, find-contact, schedule-send/scheduled/cancel-scheduled/run-scheduled, the `install` wizard). Total project coverage: 93% → 97%, 715 tests.
- Found and fixed two more local-import-shadowing test bugs: `install()` re-imports `check_signal_cli_version` and `is_service_installed` from `.config` inside its own body, so patching `signal_mcp.cli.*` for them silently no-ops — one existing test was passing only by coincidence, because this machine's own background service happens to be installed.

## [1.38.8] — 2026-09-28

### Fixed

- **On Linux, a `v10`-format Signal Desktop key could try the OS keyring password before the correct hardcoded `peanuts` password.** Signal Desktop only ever encrypts `v10` keys on Linux with `peanuts` — `v11` is the only keyring-backed format. A keyring entry left over from an unrelated app under the same label (`Signal Safe Storage` / `Electron Safe Storage`) would pick the wrong password and fail decryption for a `v10` key. Fixed at the source in `_get_keychain_password`; the `v11` path (`_require_linux_keyring_password`) was already correct and is unaffected. Also corrected a comment and error message that implied KWallet support — only libsecret-backed keyrings (via `secret-tool`) are supported.
- **`tests/test_server.py` had real order-dependent test failures**, caused by a `reset_client` fixture that reset the local store but not the module-level contact/group caches or the daemon-alive/freshen cooldowns — several tests only passed because an earlier test happened to warm that state first. Fixed the fixture and the affected tests; verified clean across 29 randomized test-order seeds (5 previously failed).

## [1.38.7] — 2026-09-28

### Fixed

- **`import-desktop` / `sync-desktop` failed on Linux with `Unknown encryptedKey format (prefix=b'v11')`** whenever Signal Desktop stores its key through a keyring (libsecret / KWallet). `_decrypt_key` only handled the macOS variant of Chromium's format: prefix `v10` and 1003 PBKDF2 iterations. Linux uses `v11` for keyring-backed keys and a single iteration, so the `v10` / `peanuts` fallback was affected too. Both prefixes are accepted now and the iteration count follows the platform. (#8)
- **A missing `secret-tool` on Linux ended in an opaque decryption error.** The keyring lookup silently fell back to the hardcoded `peanuts` password, which can never decrypt a keyring-backed (`v11`) key. For `v11` keys the import now stops with a message that says whether `secret-tool` is missing or the keyring has no Signal entry. The `peanuts` fallback is unchanged for `v10` keys. (#8)
- **The "sqlcipher not found" hint suggested `brew install sqlcipher` on every platform.** It now names the install command for the current platform. (#8)

### Changed

- `import-desktop` / `sync-desktop` print the "macOS may ask for Keychain access" note on macOS only, and the `import-desktop` help text no longer says it requires the macOS Keychain. README setup steps for the Desktop import now cover Linux. (#8)

## [1.38.6] — 2026-09-25

### Fixed

- **The 1.38.4 daemon-PID fix only handled Ctrl+C (`KeyboardInterrupt`), not `SIGTERM`** — the actual signal `launchctl kickstart` and every LaunchAgent stop/restart sends. Python's default SIGTERM disposition kills the process without running `finally` blocks, so `clear_daemon_pid()` never fired on the realistic restart path, leaving the PID file stale or, after further daemon-lifecycle churn, pointing nowhere. Added an explicit SIGTERM handler. Verified against the real LaunchAgent with 3 consecutive `launchctl kickstart -k` restarts — the PID file matched the live process every time.

## [1.38.5] — 2026-09-25

### Performance

- **Signal Desktop import committed to SQLite once per message** — a multi-thousand-message history did thousands of individual commits. Added `store.save_messages_batch` and switched the import loop to commit in chunks of 500, cutting import time for large histories.
- **`webhook.post_webhook_batch` fired all outbound POSTs concurrently with no cap** — a large catch-up batch (e.g. after being offline) could open hundreds of simultaneous connections to the webhook endpoint at once. Capped concurrency to 10 in-flight requests via a semaphore.

## [1.38.4] — 2026-09-25

### Fixed

- **`signal-mcp daemon` (the CLI command the LaunchAgent runs) never wrote the daemon PID file** — only the separate auto-spawn path in `client.py` did. `signal-mcp stop` and the stale-PID cleanup in `ensure_daemon` had no way to find or kill a daemon started this way. Now writes the PID on start and clears it on exit.

## [1.38.3] — 2026-09-25

### Fixed

- **1.38.2's cache-refresh fix (narrowing `except Exception` to `except SignalError`) exposed an unwrapped `FileNotFoundError`** from `ensure_daemon`'s `subprocess.Popen` when `signal-cli` isn't on `PATH` — worked on a machine with signal-cli installed, broke CI and any environment without it. `ensure_daemon` now wraps a missing/unrunnable binary in `SignalError`. Caught by CI going red on the 1.38.2 release; verified locally by stripping `signal-cli` from `PATH`.

## [1.38.2] — 2026-09-25

### Fixed

- **A 200 response from signal-cli's daemon can still carry per-recipient send failures** (e.g. `UNREGISTERED_FAILURE`, `IDENTITY_FAILURE`) nested in a `results` array — previously returned as if the send succeeded. `_rpc` now raises `SignalError` when it finds one.
- **`receive_direct` never checked the signal-cli subprocess's exit code**, so a failed `receive` silently returned an empty/partial message list instead of raising.
- **`_ensure_contact_cache`/`_ensure_group_cache` caught bare `Exception`**, meant to tolerate "daemon not up yet" but actually swallowing any bug in the cache-refresh path. Narrowed to `SignalError` so real bugs propagate instead of silently leaving the cache permanently unpopulated.
- **Several RPC call sites** (`list_contacts`, `list_groups`, `list_sticker_packs`, `get_user_status`, `list_accounts`, `create_group`, `join_group`) **silently substituted an empty list/dict when signal-cli returned an unexpected shape**, which read to the caller as "you have no contacts/groups" instead of an error. Now raise `SignalError` naming the RPC method.
- **`get_webhook_url` returned `None` for a corrupt/unreadable `webhook.json`**, indistinguishable from "no webhook configured". Now raises `RuntimeError`.

Bugs identified via a diff against `faces-sh/signal-mcp`'s fork; fixed directly against our existing `SignalError`/`RuntimeError` types rather than adopting the fork's envelope architecture.

### Added

- **Read-only mode.** Set `SIGNAL_MCP_READONLY=1` to run the server with every state-mutating tool (send, edit, delete, react, group/account management, scheduling, desktop import, etc.) hidden from `list_tools` and rejected by `call_tool` if called directly. 24 read-only tools (contacts, groups, conversations, search, export, status) remain available.

### Hardened

- **Stale plaintext temp files are swept** at the start of every Desktop import — the only thing that can clean up after a `SIGKILL`, which no signal handler can catch.
- **SIGTERM/SIGINT now delete the in-flight plaintext temp file** before the process exits (main-thread only, per Python's `signal` module constraints; the sweep above is the backstop for the background-thread case).
- **A single-flight lock prevents two concurrent Desktop imports** from racing on the same local store.

### Testing

- `webhook.py` coverage: 39% → 100%.
- 8 previously-untested MCP tool handlers (`set_webhook`, `get_webhook`, `find_contact`, `schedule_message`, `list_scheduled_messages`, `cancel_scheduled_message`, `run_scheduled_messages`, `submit_rate_limit_challenge`) now covered.
- Fixed a long-standing order-dependent flaky test (`test_ensure_group_cache`) caused by unreset module-level cache state between tests.
- Overall coverage: 88% → 92%, 664 tests passing.

---

## [1.38.1] — 2026-09-25

### Fixed

- **Desktop-imported replies never got a `quote_id`**, even though live-received replies already do. Signal Desktop keeps a reply's quote in the message's json blob; now extracted the same way other optional-schema columns already are.
- **`_decrypt_db_to_temp` leaked a full plaintext copy of Signal message history to the shared system temp directory on any decrypt failure** (wrong key, timeout, non-zero exit, empty output) — never cleaned up. Now written to a private, `0700` app-owned directory (`~/.local/share/signal-mcp/tmp`) and unlinked on every failure path.

Both credited to `Culper-Project/signal-mcp`'s analysis.

---

## [1.38.0] — 2026-09-25

### Added

- **Contact names now fall back to Signal Desktop's own conversation names** for people signal-cli's own contact list doesn't have a name for. Signal Desktop typically knows far more people by name than have been pushed into signal-cli — this data was already being captured during `import_desktop`/`sync_desktop`, just never read back. signal-cli's own name (including one set manually via `update_contact`) always wins; Desktop only fills gaps. Also fixes `_read_conversation_names` dropping every contact with no phone number on file — falls back to the conversation's serviceId. This is a manual-refresh feature: names reflect the last `import_desktop`/`sync_desktop` run.

Idea credited to `faces-sh/signal-mcp`'s fork.

---

## [1.37.2] — 2026-09-25

### Fixed

- **`import_from_desktop` swallowed a failed own-number lookup**, permanently attributing every outgoing message's sender to the literal string `"me"` instead of the real account number. Now raises `DesktopImportError` with a clear message instead of silently corrupting the import.
- **`call_tool` started the signal-cli daemon before validating that the tool name exists or has its required arguments**, so an unknown tool or a missing argument reported "daemon failed to start" whenever the daemon itself couldn't start — masking the real, cheaper-to-diagnose problem. Validation now runs first.

Both surfaced while reviewing forks of this project — see `faces-sh/signal-mcp`'s uniform-error-envelope commit for the original analysis (its broader architecture wasn't adopted here, just these two fixes).

---

## [1.37.1] — 2026-09-25

### Fixed

- **Signal Desktop import split every direct conversation into two, and dropped the recipient on outgoing messages to contacts with no stored phone number.** `store.get_conversation` matches `sender = ? OR recipient = ?` against a single identifier, but incoming messages were keyed by the contact's uuid (Signal Desktop leaves `source` NULL and fills `sourceServiceId`) while outgoing messages were keyed by the conversation's e164 — a read by either identifier returned only half the conversation. Found independently by two forks of this project (`faces-sh/signal-mcp`, `Culper-Project/signal-mcp`) while diagnosing corrupted imported history; verified against this repo's own code before fixing. Both directions of a direct-conversation message now use the same identifier — the conversation's own e164, falling back to its serviceId for a contact with no phone number on file. Group messages are unaffected.

---

## [1.37.0] — 2026-09-22

### Added

- **`signal-mcp doctor`** — an onboarding smoke test that catches, in one run, the class of setup failures this project has hit in practice: signal-cli missing or too old, no account detected, daemon not running, `listDevices`/`receive` round-trips actually working (not just the port being open), and stale entries in signal-cli's `msg-cache` that can silently kill the receive thread on daemon startup. When the account has multiple linked devices, it also explains that only device 1 is primary and several write tools (`update_configuration`, `block_contact`, `set_pin`, `add_device`, ...) fail on any other device — signal-cli's JSON-RPC doesn't expose which device *this* instance is, so it can't check that automatically. Skips the direct receive probe (which would otherwise always fail) when the background watch service is installed and already holds signal-cli's receive lock. Exits non-zero if any check fails.

---

## [1.36.2] — 2026-09-21

### Changed

- **README:** `sendStory` (signal-cli 0.14.6) and `terminateGroup` (0.14.8) are now listed under "Not covered" as consciously not added — both are feasible, but stories have no use case yet and terminating a group is irreversible for every member. The section intro no longer claims everything listed there is infeasible. No code changes.

---

## [1.36.1] — 2026-09-21

### Fixed

- **`Dockerfile` could never build** — the signal-cli download step extracted `signal-cli-<ver>-Linux-native/bin/signal-cli`, but the `Linux-native` tarball contains only a single top-level `signal-cli` executable, so `tar` failed with "Not found in archive" (reproduced against the real 0.14.3 tarball). Now extracts `signal-cli` directly. Verified the extraction against the 0.14.8 tarball (x86-64 ELF); the Docker image itself was not built (no Docker daemon available). The native binary is x86-64 only.

### Changed

- **Bundled signal-cli bumped 0.14.3 → 0.14.8.** signal-cli's README notes that Signal's official clients expire after three months, after which the server can make incompatible changes; 0.14.3 (April) was past that.

---

## [1.36.0] — 2026-09-04

### Fixed

- **`send_group_message`'s `mentions` never worked** — sent a JSON array of `{start,length,author}` objects, but signal-cli's mention parser calls `Pattern.matcher()` on each element expecting a `"start:length:author"` string; an object throws `ClassCastException` on signal-cli's side. Fixed to format mentions into strings. Also documented that `start`/`length` are UTF-16 code units, not codepoints.
- **`create_poll`/`vote_poll`/`terminate_poll` never worked** — used entirely fictional param names (`poll-question`, `poll-options`, `poll-multi-select`, `targetAuthor`, `targetTimestamp`, `poll-id` — none of these exist in signal-cli). Real keys are `question`/`option`/`no-multi` (multi-select is signal-cli's *default*, disabled via `no-multi`) and `poll-author`/`poll-timestamp` (a poll has no separate ID — it's identified by its message author+timestamp). `vote_poll` was also missing signal-cli's required `vote-count` field; a new local `poll_votes` table now tracks and applies it automatically.

### Removed

- **`poll_id`** parameter from `vote_poll` and `terminate_poll` — it never corresponded to anything in signal-cli's protocol.

---

## [1.35.1] — 2026-09-03

### Changed

- **10 tools now document a primary-device-only requirement**: `block_contact`, `unblock_contact`, `add_device`, `remove_device`, `update_device`, `update_configuration`, `set_pin`, `remove_pin`, `start_change_number`, `finish_change_number`. Each maps to a signal-cli command that throws `NotPrimaryDeviceException` when signal-mcp runs as a linked device (the setup this repo's own docs recommend) — confirmed by reading signal-cli's command source. The tools are unchanged and work correctly when signal-mcp is the account's primary device; the description now says so upfront instead of only surfacing it as a runtime error.

---

## [1.35.0] — 2026-09-03

### Removed

- **`get_configuration`** — called signal-cli's `getConfiguration` RPC, which has never existed in any signal-cli version (confirmed against the pinned v0.14.3 and current master's command registry, and live against a real account: always "Method not implemented"). signal-cli has no way to read configuration back, only set it. `update_configuration`/`update_account`'s descriptions no longer reference the removed tool.

### Fixed

- **`add_sticker_pack`** returned no confirmation of what was installed. Now parses `pack_id` from the URI and returns it, so callers don't need a separate `list_sticker_packs` call for the ID they need next.
- **`get_unread`**'s description said "call again with a higher limit or paginate," which didn't match actual behavior (no `offset` param exists; returned messages are marked read, so a same-limit re-call naturally advances). Corrected.
- **`run_scheduled_messages`**'s description never documented its response shape or that it's safe to call when nothing is due. Added both.

---

## [1.34.1] — 2026-09-03

### Fixed

- **`__version__` was hardcoded and never bumped** — stuck at `1.33.0` across four releases, so `signal-mcp --version`/`status` lied about what was actually running. Now sourced from installed package metadata (`importlib.metadata.version`), never hand-maintained again.
- **MCP handshake reported an empty version string** — `Server("signal-mcp")` never passed a `version` kwarg. Now passes `version=__version__`.

---

## [1.34.0] — 2026-09-03

### Added

- **`send_note_to_self` now supports rich text, attachments, and threading.** Message text supports lightweight markdown — `**bold**`, `~~strikethrough~~`, `` `monospace` `` — parsed into Signal's native `textStyle` ranges (real rendered rich text, not emoji tricks). New `attachments` param sends files (e.g. a package QR code) alongside a styled caption in one call. New `quote_author`/`quote_timestamp` params thread a follow-up note under a previous one (e.g. package status updates staying grouped together).
- **New `signal_mcp.formatting` module** — `parse_styled_text()`, a small pure function converting markdown markers to UTF-16-offset style ranges, fully unit-tested including emoji/surrogate-pair edge cases.

---

## [1.33.3] — 2026-09-03

### Fixed

- **`tools/list` crashed on the real mcp 2.0 runner** — `_list_tools` and `call_tool` were registered as request handlers but only accepted `params`, not the leading `ctx` argument `RequestHandler = Callable[[ServerRequestContext, ParamsT], Awaitable[Result]]` requires. Every `tools/list` call failed with `TypeError: _list_tools() takes 1 positional argument but 2 were given` (confirmed via Glama's build log, since local tests called the handlers directly with one arg and never caught it).

---

## [1.33.2] — 2026-09-03

### Fixed

- **Self-conversation ("note to self") queries matched every outgoing message** — `get_conversation`, `count_conversation`, `delete_conversation_messages`, and `get_messages_for_export` all bound the own-account number to both `sender` and `recipient` with `OR`, so fetching or deleting the notes-to-self thread returned/deleted every outgoing message to anyone.
- **`list_conversations` showed raw numbers/IDs instead of names** — contact/group caches were never warmed before name resolution.
- **`clear_local_store` confirm gate bypassable** — truthiness check let a non-boolean truthy value (e.g. the string `"false"`) through; now requires `confirm is True`.
- **`get_conversation` pagination crash on string offset** — `limit`/`offset` weren't cast to `int`, so a numeric-string offset raised `TypeError`.
- **Scheduled-message sends blocked the event loop** — synchronous SQLite calls in `process_scheduled_messages` now run via `asyncio.to_thread`.

---

## [1.33.1] — 2026-09-03

### Fixed

- **Docker build failure on Glama** — base image `eclipse-temurin:21-jre-bookworm` ships Python 3.11, but `pyproject.toml` requires `>=3.12`, so `pip install -e .` failed. Switched to the `-noble` tag (Ubuntu 24.04), which ships Python 3.12 by default.

---

## [1.8.0] — 2026-05-03

### UX

- **`list_conversations` now includes `unread_count` and `last_message`** — Claude can tell at a glance which conversations need attention and what the last message was, without a second round-trip
- **`get_unread` auto-marks as read** — consistent with `get_conversation`; fetching unread messages marks them read in the local store

### Tests

- **25 CLI tests** (`test_cli.py`) — covers `send`, `note`, `contacts`, `groups`, `history`, `search`, `store-stats`, `export`, `edit`, `status`; cli.py now has test coverage for the first time

### Stats
- 50 MCP tools total
- 229 tests

---

## [1.7.0] — 2026-05-03

### New tools (2 → 50 total)

- `export_messages` — export stored messages as JSON or CSV; optionally filter by conversation or date
- `search_messages` gains `sender` parameter — restrict full-text search results to one phone number

### Reliability

- **Daemon auto-restart** — on `ConnectError` during an RPC call, signal-mcp now calls `ensure_daemon()` before retrying instead of sleeping; recovers from crashed daemons without user intervention

### CLI

- `signal-mcp export [OUTPUT]` — export all (or filtered) stored messages to a file or stdout; supports `--format json|csv`, `--recipient`, `--since`

### Stats
- 50 MCP tools total
- 201 tests

---

## [1.6.0] — 2026-05-03

### Security

- **Rate limiting** — all send operations (message, group message, attachment, sticker, note-to-self) share a token-bucket limiter of 20/minute; prevents a runaway session from spamming hundreds of messages
- **E.164 phone number validation** — `send_message`, `send_attachment`, `send_sticker` validate the recipient format upfront and return a clear error instead of passing garbage to signal-cli
- **DB file permissions** — `messages.db` is created with `0600` (owner read/write only); previously world-readable on default umask

### UX

- **`list_conversations` includes contact names** — every direct conversation now has a `"name"` field with the resolved display name; no need to cross-reference `list_contacts`
- **`get_conversation` returns `total`, `has_more`, `limit`, `offset`** — Claude can now tell users "showing 50 of 312 messages" and know when to paginate
- **Actionable identity-key error messages** — "Untrusted identity key" errors now include `→ Use trust_identity to resolve` guidance; rate-limit, not-a-member, invalid-number errors also get hints

### New tools (2 → 48 total)

- `clear_local_store` — delete ALL locally stored messages (requires `confirm: true`); does not unsend anything from Signal
- `delete_local_messages` — delete locally stored messages for one contact or group

### Performance

- **SQLite connection reuse** — `store.py` uses `threading.local()` to cache one connection per thread; eliminates open/close overhead on every DB call

### Cross-platform

- **Windows Signal Desktop import** — DPAPI key decryption via `ctypes.windll.crypt32.CryptUnprotectData`; handles v10/v11 Electron key prefixes

### Stats
- 48 MCP tools total
- 188 tests

---

## [1.5.0] — 2026-05-03

### New tools (4)
- `get_configuration` — read current account settings (read receipts, typing indicators, link previews)
- `update_configuration` — toggle account settings
- `list_sticker_packs` — list all installed sticker packs with pack_id/sticker_id values needed by `send_sticker`
- `add_sticker_pack` — install a sticker pack from a `signal.art` URL

### Input validation
- All tool handlers now validate required parameters up front; missing params return a clean `"Missing required parameter(s): ..."` error instead of a bare `KeyError`

### Cross-platform Signal Desktop import
- `import-desktop` now works on **Linux** as well as macOS
  - Linux path: `~/.config/Signal/` (respects `$XDG_CONFIG_HOME`)
  - Linux keychain: tries `secret-tool` (GNOME Keyring / libsecret), falls back to `"peanuts"` (Signal Desktop's hardcoded fallback password)
  - `import_from_desktop()` accepts a `signal_dir` override for custom install paths
  - Result dict now includes `"platform"` and `"source"` fields

### Streaming receive
- New `SignalClient.receive_stream(poll_interval)` async generator — yields messages continuously, handles errors with back-off; used by `receive --watch`
- CLI `receive --watch` now uses `receive_stream` with a configurable `--interval` option (default 2 s)

### Stats
- 46 MCP tools total
- 174 tests

---

## [1.4.1] — 2026-05-03

### Performance

- **SQLite WAL mode** — `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL` on every connection; eliminates writer-reader contention and makes concurrent reads non-blocking
- **Compound indexes** — added `(sender, timestamp)`, `(recipient, timestamp)`, `(group_id, timestamp)` indexes; `get_conversation` no longer needs a full table scan to sort messages
- **Concurrent RPC** — `asyncio.Lock` replaced with `asyncio.Semaphore(4)`; up to 4 RPCs can run simultaneously (e.g. a long `receive_messages` poll no longer blocks all other tools)
- **Per-call HTTP timeouts** — `_rpc()` now accepts a `timeout` parameter (default 10 s); `receive_messages` passes `poll_timeout + 5 s` so it never races against its own poll window; health-check pings use 3 s
- **Contact cache TTL** — cache now expires after 5 minutes (`_CACHE_TTL = 300 s`); contact name changes are reflected mid-session instead of being frozen for the entire server lifetime
- **Non-blocking SQLite** — all store calls inside async methods are now wrapped with `asyncio.to_thread`; the event loop is no longer blocked during DB reads/writes (`get_conversation`, `search_messages`, `save_message`, `mark_as_read`, …)

## [1.4.0] — 2026-05-03

### Performance
- **Pre-warm daemon at server start** — `signal-mcp serve` now starts signal-cli in the background immediately, eliminating the ~15s cold-start timeout on the first MCP tool call
- **Watchdog task** — auto-restarts the daemon if it crashes mid-session
- **Concurrent RPC safety** — `asyncio.Lock` prevents interleaved requests when multiple tools run concurrently (e.g. from Cowork scheduled tasks)
- **Single-flight daemon startup** — `asyncio.Lock` on `ensure_daemon` prevents concurrent callers from spawning multiple signal-cli processes

### UX
- **Contact name resolution** — `get_conversation`, `get_unread`, `search_messages`, and `receive_messages` now include `sender_name` / `recipient_name` fields with resolved display names
- **Auto-mark as read** — `get_conversation` now marks returned received messages as read in the local store (like every Signal client)
- **signal-cli version check** — server startup fails fast with a helpful message if signal-cli is missing, too old, or not working

### New tools (4)
- `send_sticker` — send a sticker to a DM contact
- `send_group_sticker` — send a sticker to a group
- `list_attachments` — list all locally downloaded attachments (photos, files received via Signal)
- `get_attachment` — get details about a specific downloaded attachment

### Bug fixes (from Codex review)
- Contact name cache now retries on RPC failure instead of permanently freezing empty
- `get_attachment` rejects path traversal filenames (`../secret`)
- Sticker sends now persist to local store (consistent with all other send paths)
- `check_signal_cli_version` properly handles timeout and non-zero exit codes
- Background tasks (watchdog, cache pre-load) are tracked and cancelled on server shutdown

### Stats
- 42 MCP tools total
- 161 tests

---

## [1.3.3] — 2026-05-03

### Changes
- Now available on PyPI: `pip install signal-mcp`

---

## [1.3.2] — 2026-05-03

### Bug fixes
- `send_group_attachment` now saves sent record to local store (was inconsistent with `send_attachment`)
- CLI `receive --watch` no longer prints blank lines for delivery/read receipts — shows a clean receipt indicator instead

### Documentation
- README CLI section updated with `note`, `edit`, and `--offset` / `--since` examples

---

## [1.3.1] — 2026-05-03

### Bug fixes
- `edit_message` now updates the local SQLite store (body + FTS index) — history was showing stale text after edits
- `delete_group_message` — added missing server-level test

### CLI additions
- `signal-mcp note "message"` — send a note to yourself
- `signal-mcp edit <recipient> <timestamp> <message>` — edit a sent message
- `signal-mcp history` — new `--offset` option for pagination

### PyPI
- README documents the one-time trusted publisher setup on pypi.org

---

## [1.3.0] — 2026-05-03

### New tools (2)
- `send_note_to_self` — save a note to yourself (Signal's saved messages)
- `edit_message` — edit a previously sent message (DM or group)

### New capabilities on existing tools
- `send_message` / `send_group_message` — quoted replies (`quote_author` + `quote_timestamp`)
- `send_group_message` — @mention support (`mentions` array)
- `send_attachment` / `send_group_attachment` — view-once flag (`view_once: true`)
- `get_conversation` — pagination via `offset` parameter
- `update_group` — group admin management (`add_admins`, `remove_admins`)

### Reliability
- JSON-RPC client retries once on `ConnectError` before raising (handles transient daemon restarts)

### Delivery receipts
- `receive_messages` now surfaces delivery and read receipts as messages with `receipt_type: "DELIVERY"` or `"READ"` — receipts are not stored locally

### PyPI
- Added GitHub Actions trusted publisher workflow — `pip install signal-mcp` once configured on PyPI

### Stats
- 38 MCP tools total
- 131 tests

---

## [1.2.0] — 2026-05-03

### New tools (9)
- `unblock_contact` — unblock a previously blocked contact
- `remove_contact` — remove a contact from local list
- `update_profile` — update your own Signal name, about text, or avatar
- `create_group` — create a new Signal group
- `join_group` — join a group via invite link
- `list_devices` — list all devices linked to your account
- `add_device` — link a new device
- `remove_device` — unlink a device by ID
- `get_own_number` — get the Signal number this server is running as

### Improvements
- `send_read_receipt` now also marks messages as read in local store
- `send_attachment` now saves a sent record to local store (conversation history)
- `install-service` / `uninstall-service` now work on both macOS (LaunchAgent) and Linux (systemd user unit)
- 36 MCP tools total

---

## [1.1.0] — 2026-05-03

### Bug fixes
- `send_group_attachment` — was using wrong RPC method (`sendGroupMessage` instead of `send`) and passing `groupId` as a list instead of a string
- `get_conversation` — outgoing DMs were invisible; added `recipient` column to store with auto-migration for existing databases
- `get_unread` — was polling the network and filtering by a flag that was never set; now queries `is_read=0` messages from local store
- `react_to_message` — silently failed for groups; now accepts `group_id` parameter
- `send_read_receipt` — `recipient` must be an array per signal-cli JSON-RPC spec
- Desktop import — temp plaintext DB file could leak if message parsing raised an exception
- `history` / `search` CLI — were calling `ensure_daemon()` for store-only reads (slow, unnecessary)
- `send_attachment` — `~` and relative paths not expanded before sending to signal-cli

### New tools (2)
- `update_group` — rename a group, add/remove members, set disappearing message timer
- `set_expiration_timer` — set or disable disappearing messages for any DM or group

### New features
- `get_conversation` and `signal-mcp history` — new `since` parameter (ISO datetime or `YYYY-MM-DD`) to filter messages by date
- 27 MCP tools total

### Performance
- `init_db()` now runs only once per process (guarded by `_initialized` flag); no-op on repeat calls
- `detect_account()` result cached at module level — no repeated subprocess spawns
- `get_conversation` and `search_messages` no longer start the daemon (store-only reads)
- JSON-RPC request IDs now use an incrementing counter — no collision risk under concurrent calls

### Tests
- 99 tests total (was 74)
- Full `store.py` coverage: save, get_conversation (both directions), get_unread, mark_as_read, list_conversations, search, stats, schema migration
- RPC param shape tests for all fixed methods
- All tests use isolated temp databases — no global state leakage between tests

---

## [1.0.0] — 2026-05-03

Initial release.

### Features
- 25 MCP tools: send, receive, contacts, groups, conversations, history, search, attachments, reactions, typing, delete (unsend), read receipts, contact rename, leave group, identity/trust management
- Local SQLite store with FTS5 full-text search
- Sent messages saved to store for two-sided conversation history
- Signal Desktop import — decrypt and import full message history from macOS Signal Desktop app
- macOS LaunchAgent background service for continuous message capture
- Full CLI: send, receive, contacts, groups, history, search, daemon management
- Auto-starts signal-cli daemon on first use
- 74 tests, fully mocked — no signal-cli or Signal account required to run tests

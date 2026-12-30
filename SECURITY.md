# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue:

**https://github.com/googlarz/signal-mcp/security/advisories/new**

(GitHub's private vulnerability reporting. Only the maintainer can see the report.)

Helpful to include: the signal-mcp version (`signal-mcp --version`), what you did, what happened, and what you expected. A reproducer using the mocked test suite style (`pytest`, `respx`) is ideal because the project has no live Signal account in CI.

This is a one-person project, so replies are best effort. I will confirm that I received the report and keep you updated on the fix.

## Supported versions

Only the latest release on [PyPI](https://pypi.org/project/signal-mcp/) gets fixes.

## What the approval gate relies on

`SIGNAL_MCP_CONFIRM_SENDS`, and the approval that account-control tools always require, trust the MCP client application to show the question to a human and to report that human's answer. On connections without a server-to-client request channel the server returns the question and reads the answer from the client's retry; the approval is tied to that exact call and question, works once and expires after 10 minutes. The server takes the answer from the request's input responses, never from tool arguments, but it cannot tell whether a person or the client software filled them in: a client that answers by itself bypasses the gate. The native macOS dialog is meant to protect against the model, not against software that controls the screen. Approved files are sent from private copies, except the folder of a sticker pack `manifest.json`: it is compared again just before the upload, and a change made after that comparison, while signal-cli reads the folder, is not noticed. The gate covers the MCP server only, not the CLI, the background service or other programs running as you.

## What counts

In scope: reading or sending files outside the allowed send folders (`SIGNAL_MCP_SEND_ROOTS`), a state-changing tool that still runs in read-only mode (`SIGNAL_MCP_READONLY`), a gated or disabled tool that runs without approval, command or SQL injection from message content or tool arguments, leaking the local message history, and webhook or URL handling that lets a sender reach internal services.

Out of scope: anything that needs code execution as the same user or physical access to the machine, other local processes talking to the local signal-cli port (a documented trust boundary), and bugs in [signal-cli](https://github.com/AsamK/signal-cli) or libsignal themselves (please report those upstream).

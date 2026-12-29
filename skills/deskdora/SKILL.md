---
name: deskdora
description: Run desktop tasks through DeskDora, a local desktop agent for Linux, Windows and macOS, with mandatory confirmation before risky actions.
---

# DeskDora

DeskDora is a desktop agent. A phone companion controls the desktop. It does not control the phone.

## Workflow

1. Start DeskDora on the desktop and connect through its MCP server, `deskdora-mcp`, over stdio.
2. Use `run_task` for a task, `get_status` and `list_runs` to follow it, `get_run_log` for the log, and `stop` to stop it.
3. Use `observe`, `act`, `point` and `decide` for screen steps. Password, secure and unverifiable targets are refused.
4. Confirmation stays on. A run pauses before deleting, sending, submitting, installing or money actions. Approvals happen in the app or companion, never through MCP or an API key.
5. Report the run result, log evidence and any step waiting for confirmation. Do not claim a task finished while it waits for approval.

## Output

Report task status, steps completed, confirmation state and remaining work.

## Avoid

- Bypassing confirmation or autonomy limits.
- Sending secrets, passwords or API keys through task text or logs.

Profile: https://github.com/Abhisheklang
Repository: https://github.com/Abhisheklang/deskdora

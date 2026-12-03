---
name: inbox-monitor
description: Start the Conductor inbox-monitor workflow to watch Teams 1:1 chats, @mentions and Outlook mail, research the questions worth answering, and post drafted replies as cards in your Teams self chat. Thin wrapper over the conductor MCP inbox_monitor tool.
argument-hint: "[every <interval>] [settle <duration>] [no mail] [no mentions] [catch up] [dry run] [once]"
user-invocable: true
disable-model-invocation: true
---

# Conductor Inbox Monitor

Call the `conductor` MCP server's `inbox_monitor` tool once, then stop.

- Map optional extras only when stated:
  - "every <interval>" → `poll_interval: "<interval>"` (default `"2m"`)
  - "settle <duration>" → `settle: "<duration>"` (default `"10m"`)
  - "cooldown <duration>" → `cooldown: "<duration>"`
  - "no mail" / "teams only" → `include_mail: false`
  - "no mentions" → `include_mentions: false`
  - "no chats" / "no 1:1s" → `include_direct: false`
  - "external mail" → `internal_mail_only: false`
  - "gate model <m>" → `gate_model: "<m>"`; "research model <m>" → `research_model: "<m>"`
  - "max N per hour" → `max_research_per_hour: N`
  - "repos <dir>" → `repos_dir: "<dir>"`
  - "catch up" → `catch_up: true`
  - "reset" → `reset_state: true`
  - "dry run" → `dry_run: true`
  - "once" / "max polls N" → `max_polls: 1` (or `N`)
- Leave `_wait_seconds` unset.

Report the run ID and dashboard URL, and tell the user that drafts arrive as
cards in their Teams self chat: 👍 on a skipped card researches it anyway,
👍/👎 rate a draft, 🔇 mutes a thread. Don't read or answer messages yourself.
If the tool is missing or the launch fails, report the exact error and stop.

---
name: pr-monitor
description: Start the Conductor pr-monitor workflow to watch the current repository's open pull requests and spawn detached pr-review runs for new non-draft PRs and debounced updates to previously reviewed PRs. Thin wrapper over the conductor MCP pr_monitor tool.
argument-hint: "[every <interval>] [buffer <duration>] [catch up] [only requested] [include bots] [no merge] [dry run]"
user-invocable: true
disable-model-invocation: true
---

# Conductor PR Monitor

Call the `conductor` MCP server's `pr_monitor` tool once, then stop.

- Map optional extras only when stated:
  - "every <interval>" → `poll_interval: "<interval>"` (default `"5m"`)
  - "buffer <duration>" → `re_review_buffer: "<duration>"` (default `"60m"`)
  - "new buffer <duration>" → `new_pr_buffer: "<duration>"`
  - "catch up" → `catch_up: true`
  - "only requested" → `only_requested: true`
  - "include bots" → `include_bots: true`
  - "include own" → `include_own_prs: true`
  - "max concurrent N" → `max_concurrent_reviews: N`
  - "no merge" → `merge: false`
  - "ignore <check>" → `ignored_checks: [...]`
  - "reset" → `reset_state: true`
  - "dry run" → `dry_run: true`
  - "once" / "max polls N" → `max_polls: 1` (or `N`)
- Leave `_wait_seconds` unset.

Report the run ID and dashboard URL. Don't poll the repository or review PRs yourself.
If the tool is missing or the launch fails, report the exact error and stop.

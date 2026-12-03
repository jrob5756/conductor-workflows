---
name: run-monitor
description: Start the Conductor run-monitor workflow to watch local Conductor runs for failures, loops, stalls, crashes and engine tracebacks, and draft privacy-safe GitHub issues for the bugs it finds. Thin wrapper over the conductor MCP run_monitor tool.
argument-hint: "[every <interval>] [stall <duration>] [catch up] [dry run] [once]"
user-invocable: true
disable-model-invocation: true
---

# Conductor Run Monitor

Call the `conductor` MCP server's `run_monitor` tool once, then stop.

- Map optional extras only when stated:
  - "every <interval>" → `poll_interval: "<interval>"` (default `"5m"`)
  - "stall <duration>" → `stall_after: "<duration>"` (default `"45m"`)
  - "loop N" → `loop_threshold: N`
  - "ignore <workflow>" → `ignore_workflows: [...]`
  - "catch up" → `catch_up: true`
  - "reset" → `reset_state: true`
  - "dry run" → `dry_run: true`
  - "once" / "max polls N" → `max_polls: 1` (or `N`)
- Never set `autopilot` unless the user says "autopilot" in this request.
- Leave `_wait_seconds` unset.

Report the run ID and dashboard URL, and tell the user that each drafted issue
waits for their approval in the dashboard. Don't inspect runs or file issues
yourself. If the tool is missing or the launch fails, report the exact error and
stop.

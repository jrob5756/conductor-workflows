---
name: conductor-release
description: Start the Conductor conductor-release workflow, which cuts a microsoft/conductor release if changelog fragments are pending. Thin wrapper over the conductor MCP conductor_release tool.
argument-hint: "[version X.Y.Z] [force] [dry run] [repo <path>]"
user-invocable: true
disable-model-invocation: true
---

# Conductor Release

Call the `conductor` MCP server's `conductor_release` tool once, then stop.

- Pass nothing by default: the workflow releases the next patch version, and only when changelog fragments are pending.
- Map optional extras only when stated: a version (`0.2.0`, `v0.2.0`, "version 0.2.0") → `version`; "force" → `force: true`; "dry run" → `dry_run: true`; "repo <path>" → `repo`.
- Leave `_wait_seconds` unset.

Report the run ID and dashboard URL. Don't release anything yourself or poll the run.
If the tool is missing or the launch fails, report the exact error and stop.

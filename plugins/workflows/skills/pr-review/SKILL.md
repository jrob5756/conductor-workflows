---
name: pr-review
description: Start the Conductor pr-review-basic workflow for an existing pull request (number, URL, or owner/repo#N). Preview a comment-only review without approving or merging.
argument-hint: "<pr>"
user-invocable: true
disable-model-invocation: true
---

# Conductor PR Review

Call the `conductor` MCP server's `pr_review_basic` tool once, then stop.

- `pr`: the PR from the arguments (number, URL, or `owner/repo#N`). If none was given, ask for it.
- Pass only `pr`. This workflow does not run CI, approve or merge.
- Leave `_wait_seconds` unset.

Report the run ID and dashboard URL. Don't review the PR yourself or poll the run.
If the tool is missing or the launch fails, report the exact error and stop. Never substitute another reviewer.

#!/usr/bin/env python3
"""Wait for CI on the published pull request, using pr-review's CI logic unchanged.

Usage:
    wait_for_ci.py <name_with_owner> <pr_number> <ignored_checks_json>

Pins the pull request's current head, then runs pr-review's `ci.start` (reuse
passing or running Actions runs, approve fork runs awaiting approval, re-run a
failed run once) and `ci.wait` (wait up to 30 minutes for every Actions run and
every reported or required check on that head). Always prints one JSON object
and exits 0. `passed` is true only when CI finished on the pinned head with no
blocking finding; the workflow merges exactly that `head_sha`.

The CI logic is pr-review's own `ci.py`, `merge_readiness.py` and
`github_auth.py`, kept as byte-identical copies in `scripts/pr_review/` so both
workflows judge a pull request's CI the same way. They are copies, not an
import from `../../pr-review`, because a registry fetch downloads only this
workflow's directory. tests/test_pr_review_copies.py fails when they drift.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent / "pr_review"))

import ci  # noqa: E402  (copy of pr-review/scripts/ci.py)
from merge_readiness import QueryError, parse_json, query, validate_ignored_checks  # noqa: E402

HEAD_LOOKUP_TIMEOUT = 120


def result(**overrides: object) -> dict:
    payload = {
        "ok": False, "passed": False, "error": "", "head_sha": "",
        "summary": "", "findings": [], "start_summary": "",
    }
    payload.update(overrides)
    return payload


def current_head(nwo: str, pr: str) -> str:
    view = query(
        ["pr", "view", pr, "-R", nwo, "--json", "headRefOid"],
        time.monotonic() + HEAD_LOOKUP_TIMEOUT,
    )
    head = view.get("headRefOid") if isinstance(view, dict) else None
    if not isinstance(head, str) or len(head) != 40:
        raise QueryError(f"Could not read the head commit of PR #{pr}.")
    return head


def main(argv: list[str]) -> dict:
    if len(argv) != 3:
        return result(error="Usage: wait_for_ci.py <name_with_owner> <pr_number> <ignored_checks_json>")
    nwo, pr, ignored_json = argv
    head = ""
    try:
        exclusions = sorted(validate_ignored_checks(parse_json(ignored_json, "ignored_checks")))
        head = current_head(nwo, pr)
        started = ci.start(nwo, pr, head)
        if not started["ok"]:
            return result(
                head_sha=head, error=started["error"], summary=started["summary"],
                findings=started["findings"], start_summary=started["summary"],
            )
        waited = ci.wait(nwo, pr, head, started, ignored_checks=exclusions)
    except QueryError as exc:
        return result(head_sha=head, error=str(exc), summary=f"CI could not be verified: {exc}")
    return result(
        ok=waited["ok"],
        passed=waited["ok"] and not waited["findings"],
        error=waited["error"],
        head_sha=head,
        summary=waited["summary"],
        findings=waited["findings"],
        start_summary=started["summary"],
    )


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:])))

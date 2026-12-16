#!/usr/bin/env python3
"""Wait for CI on the release PR, re-running failed Actions runs once.

Usage:
    release_ci.py <name_with_owner> <pr_number> <ignored_checks_json>

The release diff touches only the changelog, pyproject.toml and uv.lock, so a
failed Actions run on it is nearly always a flaky test. wait_for_ci.py (ship's
copy, unchanged) waits once. When that wait ends with nothing but failed
Actions runs, a second call re-runs them (pr-review's `ci.start` retries a
completed failed run) and waits for the new attempt. A second failure, a
timeout or any other finding fails the pass as before; the PR stays open.
Prints the same JSON object as wait_for_ci.py and exits 0.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import wait_for_ci  # noqa: E402

RERUNNABLE = "PR CI did not pass"


def rerunnable(waited: dict) -> bool:
    findings = waited.get("findings") or []
    return bool(
        waited.get("ok") and not waited.get("passed") and findings
        and all(item.get("title") == RERUNNABLE for item in findings)
    )


def main(argv: list[str]) -> dict:
    first = wait_for_ci.main(argv)
    if not rerunnable(first):
        return first
    second = wait_for_ci.main(argv)
    second["summary"] = f"Re-ran failed CI once ({first['summary']}). {second['summary']}"
    return second


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:])))

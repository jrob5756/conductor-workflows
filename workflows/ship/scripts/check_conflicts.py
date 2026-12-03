#!/usr/bin/env python3
"""Check whether the pull request branch conflicts with its base before CI is waited on.

Usage:
    check_conflicts.py <name_with_owner> <pr_number> <branch> <repo_root> <base_branch>

Always prints one JSON object and exits 0. `conflicting` is true when GitHub
reports the pull request as CONFLICTING or a local `git merge-tree` of the two
remote branches finds conflicts. GitHub does not run pull-request CI on a branch
that cannot merge, so checking first keeps the CI wait from timing out on a
branch that needs resolving anyway.

A failed lookup is reported in `error` with `conflicting` false: the merge step
checks again, so a GitHub blip here never blocks the run.
"""

from __future__ import annotations

import json
import sys

from merge import conflict_summary, conflicting_files, read_pr


def main(argv: list[str]) -> dict:
    payload = {"ok": False, "conflicting": False, "mergeable": "UNKNOWN", "head_sha": "",
               "files": [], "conflict_summary": "", "error": ""}
    if len(argv) != 5:
        payload["error"] = "Usage: check_conflicts.py <nwo> <pr> <branch> <repo_root> <base>"
        return payload
    nwo, pr, branch, repo_root, base = argv
    try:
        view = read_pr(nwo, pr)
    except RuntimeError as exc:
        view = {}
        payload["error"] = str(exc)
    if view and view.get("state") != "OPEN":
        payload["error"] = f"PR #{pr} is {str(view.get('state')).lower()}, not open."
    mergeable = str(view.get("mergeable") or "UNKNOWN")
    files = conflicting_files(repo_root, base, branch)
    # A failed lookup still trusts git: a branch that cannot merge locally cannot merge on GitHub.
    conflicting = (not view or view.get("state") == "OPEN") and (mergeable == "CONFLICTING" or bool(files))
    payload.update(
        ok=not payload["error"] or conflicting,
        conflicting=conflicting,
        mergeable=mergeable,
        head_sha=str(view.get("headRefOid") or ""),
        files=files or [],
        conflict_summary=conflict_summary(repo_root, base, branch, files or []) if conflicting else "",
    )
    return payload


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:])))

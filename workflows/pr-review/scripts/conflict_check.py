#!/usr/bin/env python3
"""Report whether the reviewed head conflicts with its base before any review or CI starts.

Usage:
    conflict_check.py <owner/repo> <pr_number> <head_sha> <base_sha> <worktree_path>

Always prints one JSON object. GitHub does not run `pull_request` workflows on a
pull request that cannot merge, so a conflicting PR has no Actions runs at all
and the CI wait could only report that their applicability is unknown. Checking
first names the real problem and lets the reviewer choose what to do about it.

`conflicting` is true when GitHub reports the PR as conflicting or a local
`git merge-tree` of the pinned base and reviewed head finds conflicts. A failed
GitHub lookup is reported in `error` and falls back to git alone: the CI wait
and merge readiness check the PR again, so a GitHub blip here never stops a review.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

from merge_readiness import QueryError, query, validate_target

# GitHub computes mergeability in the background after a push; `mergeable` is null until then.
SETTLE_POLLS = 6
SETTLE_DELAY = 5


def read_pr(nwo: str, pr_number: str) -> dict:
    pr = {}
    for attempt in range(SETTLE_POLLS):
        pr = query(["api", f"repos/{nwo}/pulls/{pr_number}"])
        if not isinstance(pr, dict):
            raise QueryError("Pull request lookup returned a non-object.")
        if pr.get("mergeable") is not None or pr.get("state") != "open":
            return pr
        if attempt < SETTLE_POLLS - 1:
            time.sleep(SETTLE_DELAY)
    return pr


def conflicting_files(worktree: str, base_sha: str, head_sha: str) -> list[str] | None:
    """Files that conflict when the head merges into the base; None when git cannot tell."""
    proc = subprocess.run(
        ["git", "-C", worktree, "merge-tree", "--write-tree", "--name-only", "--no-messages",
         base_sha, head_sha],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode == 0:
        return []
    if proc.returncode == 1:
        return sorted({line.strip() for line in proc.stdout.splitlines()[1:] if line.strip()})
    return None


def rebase_request(base_ref: str, files: list[str]) -> str:
    where = ""
    if files:
        shown = ", ".join(f"`{name}`" for name in files[:10])
        more = f" and {len(files) - 10} more" if len(files) > 10 else ""
        where = f" in {shown}{more}"
    return (
        f"Thanks for the PR! It has merge conflicts with `{base_ref}`{where}. GitHub doesn't run "
        f"CI on a branch that can't merge, so I can't finish reviewing it yet. Could you rebase "
        f"onto the latest `{base_ref}` (or merge it in), resolve the conflicts and push? I'll take "
        f"another look once it's updated."
    )


def check(nwo: str, pr_number: str, head_sha: str, base_sha: str, worktree: str) -> dict:
    payload: dict = {
        "ok": True, "error": "", "conflicting": False, "mergeable_state": "unknown",
        "files": [], "summary": "", "base_ref": "", "head_repo": "", "head_ref": "",
        "cross_repo": False, "maintainer_can_modify": False, "can_push": False,
        "rebase_request": "",
    }
    validate_target(nwo, pr_number, head_sha)
    pr: dict = {}
    try:
        pr = read_pr(nwo, pr_number)
        current = (pr.get("head") or {}).get("sha")
        if current != head_sha:
            raise QueryError(f"Reviewed head is stale: reviewed {head_sha}, current {current}.")
    except QueryError as exc:
        payload["error"] = str(exc)
        pr = {}
    head = pr.get("head") or {}
    head_repo = (head.get("repo") or {}).get("full_name") or ""
    base_repo = ((pr.get("base") or {}).get("repo") or {}).get("full_name") or nwo
    cross_repo = bool(head_repo) and head_repo.casefold() != base_repo.casefold()
    payload.update(
        mergeable_state=str(pr.get("mergeable_state") or "unknown"),
        base_ref=str((pr.get("base") or {}).get("ref") or ""),
        head_repo=head_repo,
        head_ref=str(head.get("ref") or ""),
        cross_repo=cross_repo,
        maintainer_can_modify=pr.get("maintainer_can_modify") is True,
        # A deleted fork leaves head.repo null: nothing can be pushed to it.
        can_push=bool(head_repo and head.get("ref")) and (
            not cross_repo or pr.get("maintainer_can_modify") is True
        ),
    )
    files = conflicting_files(worktree, base_sha, head_sha)
    github_conflict = pr.get("mergeable") is False and payload["mergeable_state"] == "dirty"
    payload["conflicting"] = github_conflict or bool(files)
    payload["files"] = files or []
    if payload["conflicting"]:
        base = payload["base_ref"] or "the base branch"
        payload["summary"] = (
            f"Conflicts with `{base}` in: " + ", ".join(f"`{name}`" for name in files)
            if files else f"GitHub reports conflicts with `{base}`; the files could not be listed locally."
        )
        payload["rebase_request"] = rebase_request(base, payload["files"])
    elif files is None and not pr:
        payload["summary"] = "Mergeability could not be determined; CI and merge readiness check again."
    return payload


def main(argv: list[str]) -> dict:
    if len(argv) != 5:
        return {"ok": False, "conflicting": False, "error":
                "Usage: conflict_check.py <owner/repo> <pr_number> <head_sha> <base_sha> <worktree_path>"}
    try:
        return check(*argv)
    except QueryError as exc:
        return {"ok": False, "conflicting": False, "error": str(exc)}


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:])))

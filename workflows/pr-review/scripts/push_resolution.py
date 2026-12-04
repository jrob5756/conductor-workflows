#!/usr/bin/env python3
"""Verify and push a conflict resolution, then restore the review checkout.

Usage:
    push_resolution.py <repo_root> <worktree_path> <branch> <owner/repo> <pr_number>
                       <head_sha> <base_sha> <head_repo> <head_ref> <resolved: true|false>

Always prints one JSON object. The resolver agent judges and commits; this
script publishes, so a resolution is checked by something other than the model
that wrote it. The commit must descend from both the reviewed head and the
pinned base, carry no conflict markers, and merge cleanly into the base. It is
pushed with a plain push, which GitHub refuses if the author pushed meanwhile.

Whatever happens, the review checkout is put back on its owned branch at the
reviewed head with nothing left over, because cleanup refuses a moved or dirty
checkout. After a push the old checkout is removed so the review can restart on
the new head; otherwise it is kept for the next choice at the conflict gate.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

from merge_readiness import QueryError, query, validate_target
from pr_worktree import pinned_remote
from worktree_lifecycle import LifecycleError, cleanup_owned, git

MARKER = r"^(<{7}|>{7})( |$)"
# GitHub updates refs/pull/N/head shortly after a push; the restarted review fetches it.
HEAD_POLLS = 12
HEAD_DELAY = 5


def run(worktree: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", worktree, *args], capture_output=True, text=True, check=False)


def verify(worktree: str, head_sha: str, base_sha: str) -> str:
    if run(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        raise LifecycleError("A merge is still in progress; the resolution was not committed.")
    if git(worktree, "status", "--porcelain", "--untracked-files=no"):
        raise LifecycleError("Tracked changes are not committed; the resolution is incomplete.")
    resolution = git(worktree, "rev-parse", "HEAD")
    if resolution == head_sha:
        raise LifecycleError("No resolution commit was made.")
    for ancestor, label in ((head_sha, "reviewed head"), (base_sha, "base")):
        if run(worktree, "merge-base", "--is-ancestor", ancestor, resolution).returncode:
            raise LifecycleError(f"The resolution does not contain the {label} ({ancestor[:12]}).")
    changed = [name for name in git(worktree, "diff", "--name-only", head_sha, resolution).splitlines() if name]
    if changed:
        markers = run(worktree, "grep", "-n", "-I", "-E", MARKER, resolution, "--", *changed)
        if markers.returncode == 0:
            raise LifecycleError("Conflict markers remain: " + "; ".join(markers.stdout.splitlines()[:5]))
    if run(worktree, "merge-tree", "--write-tree", "--no-messages", base_sha, resolution).returncode:
        raise LifecycleError("The resolution still conflicts with the base.")
    return resolution


def restore(worktree: str, branch: str, head_sha: str) -> None:
    run(worktree, "merge", "--abort")
    git(worktree, "checkout", "--force", "--quiet", branch)
    git(worktree, "reset", "--hard", "--quiet", head_sha)
    git(worktree, "clean", "-ffdxq")


def wait_for_head(nwo: str, pr_number: str, sha: str) -> bool:
    for attempt in range(HEAD_POLLS):
        pr = query(["api", f"repos/{nwo}/pulls/{pr_number}"])
        if isinstance(pr, dict) and (pr.get("head") or {}).get("sha") == sha:
            return True
        if attempt < HEAD_POLLS - 1:
            time.sleep(HEAD_DELAY)
    return False


def main(argv: list[str]) -> dict:
    result = {"ok": False, "pushed": False, "new_head_sha": "", "error": "", "notes": ""}
    if len(argv) != 10:
        result["error"] = "push_resolution.py expects 10 arguments; nothing was pushed."
        return result
    repo_root, worktree, branch, nwo, pr_number, head_sha, base_sha, head_repo, head_ref, resolved = argv
    notes = []
    try:
        validate_target(nwo, pr_number, head_sha)
        if resolved == "true":
            if not head_repo or not head_ref:
                raise LifecycleError("The PR's head branch is unknown or its fork was deleted; nothing was pushed.")
            resolution = verify(worktree, head_sha, base_sha)
            remote, options = pinned_remote(f"https://github.com/{head_repo}.git", head_repo)
            git(worktree, *options, "push", "--", remote, f"{resolution}:refs/heads/{head_ref}")
            result.update(pushed=True, new_head_sha=resolution)
            try:
                settled = wait_for_head(nwo, pr_number, resolution)
            except QueryError as exc:
                settled = False
                notes.append(f"Could not confirm the new head on GitHub: {exc}")
            if not settled:
                notes.append("GitHub had not reported the new head yet; the review restarts on what it reports.")
        else:
            result["error"] = "The resolver did not resolve the conflicts; nothing was pushed."
    except (LifecycleError, QueryError) as exc:
        result["error"] = str(exc)
    try:
        restore(worktree, branch, head_sha)
    except LifecycleError as exc:
        notes.append(f"Could not restore the review checkout: {exc}")
    if result["pushed"]:
        cleanup = cleanup_owned(repo_root, worktree, branch)
        if not cleanup["ok"]:
            notes.append(f"Old review checkout retained: {cleanup['notes']}")
    result["ok"] = result["pushed"]
    result["notes"] = " ".join(notes)
    return result


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:])))

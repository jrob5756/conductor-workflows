#!/usr/bin/env python3
"""Ask the author to resolve merge conflicts with a single PR conversation comment.

Usage:
    request_rebase.py <owner/repo> <pr_number> <head_sha>   (stdin: {"body": "..."})

Always prints one JSON object. The PR is re-read first, so nothing is posted on
a closed PR or one whose head moved after the conflict check: the author may
already have fixed it.
"""

from __future__ import annotations

import json
import sys

from merge_readiness import QueryError, parse_json, query, retrying_command, validate_target


def request(nwo: str, pr_number: str, head_sha: str, body: str) -> dict:
    validate_target(nwo, pr_number, head_sha)
    if not isinstance(body, str) or not body.strip():
        raise QueryError("The rebase request is empty; nothing was posted.")
    pr = query(["api", f"repos/{nwo}/pulls/{pr_number}"])
    if not isinstance(pr, dict) or pr.get("state") != "open":
        raise QueryError("The pull request is no longer open; nothing was posted.")
    current = (pr.get("head") or {}).get("sha")
    if current != head_sha:
        raise QueryError(
            f"The head moved since the conflict check ({head_sha[:12]} → {str(current)[:12]}); "
            "the author may already have resolved it. Nothing was posted."
        )
    proc = retrying_command(
        ["api", "--method", "POST", f"repos/{nwo}/issues/{pr_number}/comments", "-f", f"body={body.strip()}"],
        mutation=True,
    )
    if proc.returncode:
        raise QueryError(proc.stderr.strip() or "Posting the comment failed.")
    comment = parse_json(proc.stdout, "Comment creation")
    return {"ok": True, "error": "", "comment_url": str(comment.get("html_url") or "")}


def main(argv: list[str], stdin: str) -> dict:
    try:
        if len(argv) != 3:
            raise QueryError("Usage: request_rebase.py <owner/repo> <pr_number> <head_sha>")
        data = parse_json(stdin, "Rebase request input")
        if not isinstance(data, dict):
            raise QueryError("Rebase request input must be an object.")
        return request(*argv, data.get("body"))
    except QueryError as exc:
        return {"ok": False, "error": str(exc), "comment_url": ""}


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:], sys.stdin.read())))

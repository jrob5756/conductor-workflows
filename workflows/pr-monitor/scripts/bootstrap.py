#!/usr/bin/env python3
"""Preflight for pr-monitor: resolve repo, select GitHub identity, validate inputs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import urlparse
import uuid

from durations import MAX_WAIT_SECONDS, parse_duration_seconds
from github_auth import AuthError, select_account
from state import default_state_path


def emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload))
    sys.exit(0)


def fail(message: str, *, auth_error: bool = False) -> None:
    emit({
        "ok": False,
        "auth_error": auth_error,
        "error": message,
        "repo_root": "",
        "repo_name": "",
        "name_with_owner": "",
        "host": "",
        "gh_user": "",
        "gh_logins": [],
        "auth_source": "",
        "auth_notice": "",
        "pr_review_workflow": "",
        "state_file": "",
        "session_id": "",
        "poll_interval_seconds": 0,
        "re_review_buffer_seconds": 0,
        "new_pr_buffer_seconds": 0,
        "max_concurrent_reviews": 0,
        "max_polls": 0,
    })


def run(args: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(args, capture_output=True, text=True, timeout=15)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def repository_from_remote(remote: str) -> tuple[str, str]:
    if "://" not in remote:
        remote = "ssh://" + remote.replace(":", "/", 1)
    parsed = urlparse(remote)
    nwo = parsed.path.strip("/").removesuffix(".git")
    if not parsed.hostname or not re.fullmatch(r"[\w.-]+/[\w.-]+", nwo):
        raise ValueError("The origin remote must name a GitHub owner/repository.")
    return parsed.hostname, nwo


def resolve_pr_review_workflow(override: str, workflow_dir: str) -> str:
    candidate = override.strip()
    if candidate:
        return candidate
    if workflow_dir:
        sibling = Path(workflow_dir).resolve().parent / "pr-review" / "workflow.yaml"
        if sibling.is_file():
            return str(sibling)
    return "pr-review"


def parse_non_negative_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative integer, not boolean.")
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a non-negative integer (got {value!r}).") from exc
    if not numeric.is_integer() or numeric < 0:
        raise ValueError(f"{name} must be a non-negative integer (got {value!r}).")
    return int(numeric)


def main(argv: list[str]) -> None:
    try:
        workflow_dir = argv[0] if argv else ""
        raw_stdin = sys.stdin.read().strip()
        wf_input = json.loads(raw_stdin) if raw_stdin else {}
        if not isinstance(wf_input, dict):
            fail("Workflow input payload must be a JSON object.")

        poll_interval_seconds = parse_duration_seconds(
            wf_input.get("poll_interval", "5m"),
            allow_zero=False,
            max_seconds=MAX_WAIT_SECONDS,
        )
        re_review_buffer_seconds = parse_duration_seconds(
            wf_input.get("re_review_buffer", "60m"),
            allow_zero=True,
        )
        new_pr_buffer_seconds = parse_duration_seconds(
            wf_input.get("new_pr_buffer", "0m"),
            allow_zero=True,
        )
        max_concurrent_reviews = parse_non_negative_int(
            wf_input.get("max_concurrent_reviews", 3), "max_concurrent_reviews"
        )
        max_polls = parse_non_negative_int(
            wf_input.get("max_polls", 0), "max_polls"
        )

        if not shutil.which("conductor"):
            fail("Could not find 'conductor' on PATH; pr-monitor needs it to spawn pr-review runs.")
        if not shutil.which("gh"):
            fail("Could not find 'gh' (GitHub CLI) on PATH.")

        rc, repo_root, err = run(["git", "rev-parse", "--show-toplevel"])
        if rc != 0 or not repo_root:
            fail(f"Not inside a git repository (cwd {os.getcwd()}). {err}")

        rc, out, _ = run(["gh", "repo", "view", "--json", "nameWithOwner,url"])
        repo_meta = json.loads(out) if rc == 0 and out else {}
        if isinstance(repo_meta, dict) and repo_meta.get("nameWithOwner") and repo_meta.get("url"):
            host = urlparse(str(repo_meta["url"])).hostname
            nwo = str(repo_meta["nameWithOwner"])
        else:
            rc, remote, _ = run(["git", "remote", "get-url", "origin"])
            if rc != 0:
                fail("Could not determine the target GitHub repository from origin.")
            host, nwo = repository_from_remote(remote)
        if not host:
            fail("Could not determine the target GitHub host.")

        identity, repo = select_account(host, nwo)
        canonical = repo.get("full_name")
        if not isinstance(canonical, str) or not canonical:
            fail("GitHub returned incomplete repository metadata.")

        state_override = str(wf_input.get("state_file") or "").strip()
        state_path = (
            Path(os.path.expanduser(state_override)).resolve()
            if state_override
            else default_state_path(host, canonical)
        )
        pr_review_workflow = resolve_pr_review_workflow(
            str(wf_input.get("pr_review_workflow") or ""), workflow_dir
        )

        emit({
            "ok": True,
            "auth_error": False,
            "error": "",
            "repo_root": repo_root,
            "repo_name": os.path.basename(repo_root),
            "name_with_owner": canonical,
            "host": host,
            **identity,
            "pr_review_workflow": pr_review_workflow,
            "state_file": str(state_path),
            "session_id": uuid.uuid4().hex[:12],
            "poll_interval_seconds": poll_interval_seconds,
            "re_review_buffer_seconds": re_review_buffer_seconds,
            "new_pr_buffer_seconds": new_pr_buffer_seconds,
            "max_concurrent_reviews": max_concurrent_reviews,
            "max_polls": max_polls,
        })
    except AuthError as exc:
        fail(str(exc), auth_error=True)
    except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError) as exc:
        fail(f"PR monitor preflight failed: {exc}")


if __name__ == "__main__":
    main(sys.argv[1:])

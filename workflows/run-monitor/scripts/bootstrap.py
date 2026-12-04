#!/usr/bin/env python3
"""Preflight for run-monitor: validate inputs, check gh, locate the engine and the public workflows."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from common import (
    default_log_dir,
    default_state_path,
    emit,
    parse_duration_seconds,
    read_stdin_json,
)
from schedule import parse_schedule

REPO_RE = re.compile(r"^[A-Za-z0-9][\w.-]*/[\w.-]+$")


TRANSIENT = re.compile(r"timeout|timed out|TLS handshake|connection (?:reset|refused)|EOF|"
                       r"temporar|no such host|network is unreachable|HTTP 5\d\d", re.IGNORECASE)


def fail(message: str) -> None:
    emit({"ok": False, "error": message, "state_file": "", "summary": message})


def run(args: list[str], timeout: int = 30) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", f"{args[0]} timed out after {timeout}s"
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def run_gh(args: list[str], attempts: int = 3) -> tuple[int, str, str]:
    """Run gh, retrying network blips so a flaky connection does not end the monitor."""
    for attempt in range(attempts):
        rc, out, err = run(["gh", *args])
        if rc == 0 or not TRANSIENT.search(err) or attempt == attempts - 1:
            return rc, out, err
        time.sleep(2 * (attempt + 1))
    return rc, out, err


def non_negative(value: object, name: str, *, integer: bool = True) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative number, not boolean.")
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a non-negative number (got {value!r}).") from exc
    if number < 0 or (integer and not number.is_integer()):
        kind = "integer" if integer else "number"
        raise ValueError(f"{name} must be a non-negative {kind} (got {value!r}).")
    return int(number) if integer else number


def engine_dir() -> str:
    """The installed Conductor package directory, read from the CLI's own interpreter."""
    exe = shutil.which("conductor")
    if not exe:
        return ""
    try:
        with open(exe, encoding="utf-8", errors="replace") as handle:
            first = handle.readline().strip()
    except OSError:
        return ""
    python = first[2:].strip().split()[0] if first.startswith("#!") else ""
    if not python or not os.path.exists(python):
        return ""
    rc, out, _ = run([python, "-c", "import conductor, os; print(os.path.dirname(conductor.__file__))"])
    return out if rc == 0 and os.path.isdir(out) else ""


INDEX_PATH_RE = re.compile(r"^\s+path:\s*['\"]?([^'\"\s]+)", re.MULTILINE)
WORKFLOW_NAME_RE = re.compile(r"^workflow:\s*\n(?:[ \t]+.*\n)*?[ \t]+name:\s*['\"]?([\w.-]+)", re.MULTILINE)


def fetch_from_github(source: dict, rel: str) -> str:
    """A file of the registry at the snapshot's commit, or "" when gh cannot read it."""
    if source.get("registry_type") != "github" or not source.get("source") or not source.get("full_sha"):
        return ""
    rc, out, _ = run_gh(["api", f"repos/{source['source']}/contents/{rel}?ref={source['full_sha']}",
                         "-H", "Accept: application/vnd.github.raw"])
    return out if rc == 0 else ""


def public_workflows(workflow_dir: str, fetch=fetch_from_github) -> tuple[str, dict[str, str]]:
    """The registry root and its published workflows (name -> path), read from index.yaml.

    Run from the registry, the workflow sits in Conductor's cache snapshot
    (<registry>/<sha>/), which holds only the workflows fetched so far; the
    index and source are under <registry>/_meta/<sha>/, and the rest are
    read from GitHub at that commit. Parsed with regular expressions so the
    monitor needs no YAML library.
    """
    root = Path(workflow_dir).resolve().parents[1] if workflow_dir else None
    if not root:
        return "", {}
    meta = root.parent / "_meta" / root.name
    index = next((p for p in (root / "index.yaml", meta / "index.yaml") if p.is_file()), None)
    if not index:
        return "", {}
    try:
        source = json.loads((meta / "source.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        source = {}
    found: dict[str, str] = {}
    for rel in INDEX_PATH_RE.findall(index.read_text(encoding="utf-8")):
        target = root / rel
        text = target.read_text(encoding="utf-8") if target.is_file() else fetch(source, rel) if source else ""
        name = WORKFLOW_NAME_RE.search(text)
        if name:
            found[name.group(1)] = rel
    return str(root), found


def resolve_issue_workflow(override: str, workflow_dir: str) -> str:
    if override.strip():
        return override.strip()
    sibling = Path(workflow_dir).resolve() / "issue.yaml" if workflow_dir else None
    return str(sibling) if sibling and sibling.is_file() else "run-issue"


def main(argv: list[str]) -> None:
    try:
        workflow_dir = argv[0] if argv else ""
        cfg = read_stdin_json()
        schedule = parse_schedule(cfg.get("schedule") or "*/15 7-22 * * *")
        stall_after = parse_duration_seconds(cfg.get("stall_after", "45m"))
        loop_threshold = non_negative(cfg.get("loop_threshold", 8), "loop_threshold")
        cost_factor = non_negative(cfg.get("cost_outlier_factor", 3), "cost_outlier_factor", integer=False)
        min_cost = non_negative(cfg.get("min_outlier_cost", 1), "min_outlier_cost", integer=False)
        baseline_samples = non_negative(cfg.get("baseline_samples", 5), "baseline_samples")
        max_polls = non_negative(cfg.get("max_polls", 0), "max_polls")
        max_open_issues = non_negative(cfg.get("max_open_issues", 3), "max_open_issues")
        ignore = cfg.get("ignore_workflows") or []
        if not isinstance(ignore, list) or not all(isinstance(x, str) for x in ignore):
            raise ValueError("ignore_workflows must be a list of workflow names.")

        repos = {}
        for key in ("engine_repo", "workflows_repo"):
            value = str(cfg.get(key) or "").strip()
            if not REPO_RE.match(value):
                raise ValueError(f"{key} must be an owner/repository slug (got {value!r}).")
            repos[key] = value

        log_dir = Path(os.path.expanduser(str(cfg.get("log_dir") or ""))).resolve() if cfg.get("log_dir") \
            else default_log_dir()
        state_file = Path(os.path.expanduser(str(cfg.get("state_file") or ""))).resolve() \
            if cfg.get("state_file") else default_state_path()

        if cfg.get("reset_state") and not cfg.get("dry_run"):
            for stale in (state_file, state_file.parent / "cases"):
                if stale.is_dir():
                    shutil.rmtree(stale)
                elif stale.exists():
                    stale.unlink()

        if not shutil.which("gh"):
            fail("Could not find 'gh' (GitHub CLI) on PATH; it is needed to search and file issues.")
        rc, login, err = run_gh(["api", "user", "--jq", ".login"])
        if rc != 0 or not login:
            if TRANSIENT.search(err):
                fail(f"Could not reach GitHub ({err}). Check the connection and start the monitor again.")
            fail(f"gh is not authenticated for github.com ({err or 'no login returned'}). Run 'gh auth login'.")
        notices = []
        for key, repo in repos.items():
            rc, out, err = run_gh(["repo", "view", repo, "--json", "hasIssuesEnabled", "--jq", ".hasIssuesEnabled"])
            if rc != 0 and TRANSIENT.search(err):
                # Filing is hours away at the earliest; file_issue reports it if GitHub is still unreachable.
                notices.append(f"Could not confirm {repo} accepts issues ({err}).")
            elif rc != 0:
                fail(f"Cannot read {repo} ({key}) as {login}: {err}")
            elif out.strip() != "true":
                fail(f"{repo} ({key}) does not accept issues.")

        registry_root, public = public_workflows(workflow_dir)
        engine = engine_dir()
        rc, version, _ = run(["conductor", "--version"]) if shutil.which("conductor") else (1, "", "")
        emit({
            "ok": True,
            "error": "",
            "session_id": uuid.uuid4().hex[:12],
            "log_dir": str(log_dir),
            "state_file": str(state_file),
            "engine_dir": engine,
            "conductor_version": version.split()[-1].lstrip("v") if rc == 0 and version else "",
            "registry_root": registry_root,
            "public_workflows": public,
            "engine_repo": repos["engine_repo"],
            "workflows_repo": repos["workflows_repo"],
            "schedule": schedule.text,
            "stall_after_seconds": stall_after,
            "loop_threshold": loop_threshold,
            "cost_outlier_factor": cost_factor,
            "min_outlier_cost": min_cost,
            "baseline_samples": baseline_samples,
            "max_polls": max_polls,
            "max_open_issues": max_open_issues,
            "issue_workflow": resolve_issue_workflow(str(cfg.get("issue_workflow") or ""), workflow_dir),
            "ignore_workflows": ignore,
            "summary": " ".join([f"Watching {log_dir} for Conductor runs; filing as {login}.", *notices]),
        })
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        fail(f"run-monitor preflight failed: {exc}")


if __name__ == "__main__":
    main(sys.argv[1:])

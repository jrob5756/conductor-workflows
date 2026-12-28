#!/usr/bin/env python3
"""Bounded, read-only evidence for a failed Actions job. Never checkpoint raw logs."""

import json
import re
import subprocess
import sys
import time
from urllib.parse import quote

from merge_readiness import QueryError, command, query, validate_target
from pr_kind import excerpt_from, numstat

MAX_JOBS = 4
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SECRET = re.compile(
    r"(?i)https?://\S+|(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)\S+|"
    r"\b(?:bearer|authorization|password|secret|token|api[_-]?key)\b[\s:='\"-]+\S+|"
    r"[\w.+-]+@[\w.-]+\.\w+|[A-Za-z0-9+/=]{45,}"
)
SIGNAL = re.compile(
    r"^(?:FAILED |ERROR |E\s+|>\s+|##\[error\]|FAIL\s|Error:|AssertionError|"
    r"(?:tests?|src)[/\\].+:\d+|[\w./-]+\.(?:ts|js|go|rs|cs|py)[:(]\d+|.*\d+ failed,)"
)


def clean(value):
    return SECRET.sub("[redacted]", ANSI.sub("", str(value)))


def extract(log):
    lines = []
    for raw in log[-2_000_000:].splitlines():
        line = re.sub(r"^\ufeff?\d{4}-\d\d-\d\dT\S+ ", "", ANSI.sub("", raw)).strip()
        if SIGNAL.match(line[:500]) and "Warning:" not in line:
            lines.append(clean(line[:350]))
    return "\n".join(lines[-24:])[-3800:]


def get(path, deadline):
    try:
        return query(["api", path], deadline)
    except QueryError:
        return None


def job_excerpt(root, job_id, deadline):
    try:
        args = ["api", f"{root}/actions/jobs/{job_id}/logs"]
        proc = command([*args, "--allow-escape-sequences"], deadline)
        if proc.returncode and "unknown flag" in proc.stderr:
            proc = command(args, deadline)
        if not proc.returncode and (excerpt := extract(proc.stdout)):
            return excerpt
    except (QueryError, UnicodeError):
        pass
    notes = get(f"{root}/check-runs/{job_id}/annotations?per_page=5", deadline)
    if isinstance(notes, list):
        return "\n".join(clean(note.get("message", "")[:300]) for note in notes
                         if note.get("annotation_level") == "failure")
    return ""


def comparisons(root, run, base, branch, deadline):
    """Use GitHub's attempt history, including skipped approval attempts, not a local log cache."""
    run_id, attempt = run["id"], run["expected_attempt"]
    yield from (("same run", run_id, i) for i in range(attempt - 1, max(0, attempt - 3), -1))
    path = f"{root}/actions/workflows/{run['workflow_id']}/runs"
    seen = {run_id}
    _, _, _, repo, ref = run["execution_identity"]
    for label, selector, limit in (
        ("pinned base", f"head_sha={base}&event=push", 1),
        ("prior head branch", f"branch={quote(ref, safe='')}&event=pull_request", 2),
        ("recent base branch", f"branch={quote(branch, safe='')}&event=push", 3),
    ):
        data = get(f"{path}?{selector}&status=completed&per_page=10", deadline)
        for other in (data or {}).get("workflow_runs", []):
            if other["id"] in seen or other["conclusion"] not in ("success", "failure"):
                continue
            if label == "prior head branch" and (not repo or not ref or
                    (other.get("head_repository") or {}).get("full_name") != repo):
                continue
            seen.add(other["id"])
            yield label, other["id"], other["run_attempt"]
            limit -= 1
            if not limit:
                break


def history(root, run, jobs, base, branch, deadline):
    records = []
    names = {j["name"] for j in jobs}
    for source, run_id, attempt in comparisons(root, run, base, branch, deadline):
        data = get(f"{root}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", deadline)
        if not data:
            continue
        matched = []
        for job in data.get("jobs", []):
            if job["name"] not in names:
                continue
            item = {"name": job["name"], "conclusion": job["conclusion"]}
            if job["conclusion"] == "failure":
                item["failure"] = job_excerpt(root, job["id"], deadline)[-900:]
            matched.append(item)
        records.append({"source": source, "run_id": run_id, "attempt": attempt, "matching_jobs": matched})
    return records


def change_context(worktree, base, head, runs):
    paths = [f["path"] for f in numstat(worktree, base, head)]
    logs = "\n".join(job["failure"] for run in runs for job in run["jobs"]).replace("\\", "/")
    related = [p for p in paths if p in logs or p.rsplit("/", 1)[0] + "/" in logs]
    ordered = sorted(related, key=lambda p: p not in logs)
    diff = subprocess.run(
        ["git", "-C", worktree, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
         "--no-color", "-U2", f"{base}...{head}", "--", *(ordered or paths)[:15]],
        capture_output=True, text=True, errors="replace", timeout=12, check=True,
    )
    return {"changed_paths": paths[:150], "relevant_diff": clean(excerpt_from(diff.stdout.splitlines(True)))}


def gather(nwo, number, head, base, worktree, findings):
    validate_target(nwo, number, head)
    validate_target(nwo, number, base)
    root = f"repos/{nwo}"
    deadline = time.monotonic() + 85
    runs = []
    remaining = MAX_JOBS
    for finding in findings:
        run = finding.get("actions")
        if not run or not remaining:
            continue
        jobs = [{**job, "failure": job_excerpt(root, job["id"], deadline)} for job in run["jobs"][:remaining]]
        remaining -= len(jobs)
        runs.append({"run_id": run["id"], "attempt": run["expected_attempt"], "jobs": jobs,
                     "omitted_jobs": len(run["jobs"]) - len(jobs)})
    if not runs:
        return {}
    pr = get(f"{root}/pulls/{number}", deadline)
    for row in runs:
        run = next(f["actions"] for f in findings if f.get("actions", {}).get("id") == row["run_id"])
        if pr and pr["head"]["sha"] == head:
            row["history"] = history(root, run, row["jobs"], base, pr["base"]["ref"], deadline)
    try:
        change = change_context(worktree, base, head, runs)
    except (OSError, ValueError, subprocess.SubprocessError):
        change = {}
    return {"runs": runs, **change}


if __name__ == "__main__":
    try:
        evidence = gather(*sys.argv[1:], json.load(sys.stdin))
    except (QueryError, ValueError, TypeError, AttributeError, KeyError, IndexError):
        evidence = {}
    print(json.dumps({"ok": bool(evidence), "evidence": evidence}))

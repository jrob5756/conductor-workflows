#!/usr/bin/env python3
"""Triage failed CI with a decision model before the CI fixer starts.

Usage:
    ci_triage.py gather < {"nwo", "ci", "change_summary", "files_changed", "previous"}
    ci_triage.py apply  < {"ci", "gathered", "decision", "decision_model", "previous"}

`gather` runs when `ci_wait` reports a finished, failed CI and an automatic round
is left. It decides whether the failure can be triaged at all and, if so,
collects a small context for the `ci_triage` decision step: each failed Actions
job's name, failed steps, annotations and the tail of its log. A head is
triaged only on its first failure, and only when every finding is a failed
Actions run, because `ci_wait` re-runs exactly those on entry and nothing else.

`apply` turns the decision into an action. CI is re-run (by routing back to
`ci_wait`, the same path the CI fixer's `retry_ci` takes) only when the model
is at least RERUN_CONFIDENT sure the failure is flaky or infrastructure and
this head has not been re-run on such a verdict before. Everything else goes
to the CI fixer as before, with the model's guess as a hint.

Both modes read their own previous output from stdin (`previous`) so the
record of triaged heads and re-runs survives every loop of the run. Both
always print one JSON object and exit 0.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys

RERUN_CONFIDENT = 0.85
RERUN_VERDICTS = ("flaky", "infrastructure")
RERUNNABLE_FINDING = "PR CI did not pass"

MAX_JOBS = 6
LOG_TAIL_LINES = 60
LOG_TAIL_CHARS = 6000
MAX_ANNOTATIONS = 5
ANNOTATION_CHARS = 500
GH_TIMEOUT = 60

JOB_URL = re.compile(r"github\.com/[^/\s]+/[^/\s]+/actions/runs/(\d+)/job/(\d+)")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def gh(args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return proc.returncode, proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)


def failed_job_ids(findings: list) -> list[tuple[str, str]]:
    """(run_id, job_id) for every failed job ci_wait listed, in order, without duplicates."""
    seen, ids = set(), []
    for item in findings:
        for run_id, job_id in JOB_URL.findall(str((item or {}).get("body", ""))):
            if job_id not in seen:
                seen.add(job_id)
                ids.append((run_id, job_id))
    return ids


def log_tail(text: str) -> str:
    """The lines around the last `##[error]`, or the end of the log, without timestamps or colour."""
    lines = [ANSI.sub("", TIMESTAMP.sub("", line)) for line in text.splitlines()]
    errors = [i for i, line in enumerate(lines) if "##[error]" in line]
    end = errors[-1] + 1 if errors else len(lines)
    tail = "\n".join(lines[max(0, end - LOG_TAIL_LINES):end]).strip()
    return tail[-LOG_TAIL_CHARS:]


def job_details(nwo: str, run_id: str, job_id: str) -> dict:
    job = {"run_id": run_id, "job_id": job_id, "name": "", "conclusion": "", "failed_steps": [],
           "annotations": [], "log_tail": ""}
    rc, out = gh(["api", f"repos/{nwo}/actions/jobs/{job_id}"])
    if rc == 0:
        try:
            data = json.loads(out)
        except ValueError:
            data = {}
        job["name"] = data.get("name") or ""
        job["conclusion"] = data.get("conclusion") or ""
        job["workflow"] = data.get("workflow_name") or ""
        job["failed_steps"] = [
            step.get("name") or "" for step in data.get("steps") or []
            if step.get("conclusion") not in (None, "success", "skipped", "neutral")
        ]
    rc, out = gh(["api", f"repos/{nwo}/check-runs/{job_id}/annotations"])
    if rc == 0:
        try:
            notes = json.loads(out)
        except ValueError:
            notes = []
        job["annotations"] = [
            f"{note.get('annotation_level') or 'notice'}: {(note.get('message') or '')[:ANNOTATION_CHARS]}"
            for note in (notes if isinstance(notes, list) else [])[:MAX_ANNOTATIONS]
        ]
    # Raw logs carry ANSI colour, which newer gh refuses to print without the
    # flag and older gh does not know; log_tail strips it either way.
    rc, out = gh(["api", f"repos/{nwo}/actions/jobs/{job_id}/logs", "--allow-escape-sequences"])
    if rc != 0 and "unknown flag" in out:
        rc, out = gh(["api", f"repos/{nwo}/actions/jobs/{job_id}/logs"])
    job["log_tail"] = log_tail(out) if rc == 0 else f"(log unavailable: {out.strip()[:200]})"
    return job


def gather(data: dict, fetch=job_details) -> dict:
    ci = data.get("ci") or {}
    previous = data.get("previous") or {}
    head = ci.get("head_sha") or ""
    seen = list(previous.get("seen_heads") or [])
    payload = {"triage": False, "reason": "", "head_sha": head, "ci_summary": ci.get("summary") or "",
               "seen_heads": seen, "context": {}}

    def skip(reason: str) -> dict:
        payload["reason"] = reason
        return payload

    if not head:
        return skip("CI did not report a head commit.")
    if head in seen:
        return skip(f"{head[:12]} already failed once this run; a second failure goes to the CI fixer.")
    payload["seen_heads"] = seen + [head]
    findings = ci.get("findings") or []
    if not findings or any((item or {}).get("title") != RERUNNABLE_FINDING for item in findings):
        return skip("Not every failure is a failed Actions run, so a re-run alone could not make CI pass.")
    ids = failed_job_ids(findings)
    if not ids:
        return skip("CI did not name any failed Actions job to read.")
    jobs = [fetch(data.get("nwo") or "", run_id, job_id) for run_id, job_id in ids[:MAX_JOBS]]
    if not any(job["log_tail"] and not job["log_tail"].startswith("(log unavailable") or job["annotations"]
               for job in jobs):
        return skip("No log or annotation could be read for any failed job.")
    payload["triage"] = True
    payload["reason"] = f"Read {len(jobs)} failed job(s)" + (
        f" of {len(ids)}" if len(ids) > len(jobs) else "") + "."
    payload["context"] = {
        "change_summary": data.get("change_summary") or "",
        "files_changed": list(data.get("files_changed") or [])[:50],
        "head_sha": head,
        "failed_jobs": jobs,
        "failed_jobs_not_shown": max(0, len(ids) - len(jobs)),
    }
    return payload


def verdict_from(decision: dict, model: str) -> dict:
    """{verdict, probability, rerun_probability, probabilities, model}, or {} when the decision failed."""
    answer = (decision or {}).get("cause") or {}
    value = answer.get("value")
    if not (decision or {}).get("ok") or not value:
        return {}
    probabilities = {k: float(v or 0.0) for k, v in (answer.get("probabilities") or {}).items()}
    return {
        "verdict": value,
        "probability": probabilities.get(value, 0.0),
        "rerun_probability": sum(probabilities.get(v, 0.0) for v in RERUN_VERDICTS),
        "probabilities": probabilities,
        "model": decision.get("model") or model,
    }


def pct(value: float) -> str:
    return f"{round(value * 100)}%"


def apply(data: dict) -> dict:
    gathered = data.get("gathered") or {}
    ci = data.get("ci") or {}
    previous = data.get("previous") or {}
    head = gathered.get("head_sha") or ""
    rerun_heads = list(previous.get("rerun_heads") or [])
    history = list(previous.get("history") or [])
    verdict = verdict_from(data.get("decision") or {}, data.get("decision_model") or "")
    payload = {
        "rerun": False, "verdict": verdict.get("verdict", ""), "probability": verdict.get("probability", 0.0),
        "model": verdict.get("model", ""), "reason": "", "hint": "", "head_sha": head,
        "ci_summary": ci.get("summary") or "", "rerun_heads": rerun_heads,
        "reruns": int(previous.get("reruns") or 0), "history": history,
    }

    if not head or head != ci.get("head_sha") or not gathered.get("triage"):
        # Only reachable if routing changes; never act on another head's logs.
        payload["reason"] = "The triage context does not match the current CI result."
    elif not verdict:
        decision = data.get("decision") or {}
        payload["reason"] = (
            f"The decision model gave no answer ({decision.get('error_kind') or 'no output'}); the CI fixer decides."
        )
    else:
        label = f"{verdict['model']}: {verdict['verdict']} ({pct(verdict['probability'])})"
        if verdict["verdict"] in RERUN_VERDICTS and verdict["rerun_probability"] >= RERUN_CONFIDENT:
            if head in rerun_heads:
                payload["reason"] = f"{label}, but {head[:12]} was already re-run once on such a verdict."
            else:
                payload["rerun"] = True
                payload["reason"] = (
                    f"{label}; flaky or infrastructure {pct(verdict['rerun_probability'])} — "
                    f"re-running the failed runs on {head[:12]} without the CI fixer."
                )
        else:
            payload["reason"] = f"{label} is below the {pct(RERUN_CONFIDENT)} needed to re-run without a diagnosis."
        if not payload["rerun"]:
            odds = ", ".join(f"{k} {pct(v)}" for k, v in verdict["probabilities"].items())
            payload["hint"] = (
                f"A quick decision model ({verdict['model']}) read only the failed jobs' log tails and guessed "
                f"`{verdict['verdict']}` ({odds}). It is a hint, not a diagnosis: check it yourself."
            )

    if payload["rerun"]:
        payload["rerun_heads"] = rerun_heads + [head]
        payload["reruns"] += 1
    if head:
        payload["history"] = history + [{
            "head_sha": head, "verdict": payload["verdict"], "probability": payload["probability"],
            "action": "rerun" if payload["rerun"] else "ci_fixer", "reason": payload["reason"],
        }]
    return payload


def main(argv: list[str], stdin: str) -> dict:
    if len(argv) != 1 or argv[0] not in ("gather", "apply"):
        return {"triage": False, "rerun": False, "reason": "Usage: ci_triage.py <gather|apply> < json"}
    mode = gather if argv[0] == "gather" else apply
    try:
        data = json.loads(stdin or "{}")
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
    except ValueError as exc:
        return {**mode({}), "reason": f"Malformed input: {exc}"}
    return mode(data)


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:], sys.stdin.read())))

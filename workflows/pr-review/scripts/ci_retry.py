#!/usr/bin/env python3
"""Retry only failed jobs selected in triage, then reuse ci.wait's attempt barriers."""

import json
import sys
import time

import ci
from merge_readiness import QueryError, command, query, validate_target


def retry(nwo, number, head, start, findings, decisions):
    validate_target(nwo, number, head)
    tracked = {item["id"]: item for item in ci.validate_tracking(start, nwo, number, head)}
    selected = decisions["retry"]
    eligible = {f["actions"]["id"]: f["actions"] for f in findings if f.get("actions")}
    if (not isinstance(selected, list) or not selected or not isinstance(decisions.get("saved"), dict)
            or not all(type(i) is int and i in eligible for i in selected)
            or len(set(selected)) != len(selected)):
        raise QueryError("Invalid CI retry selection.")

    deadline = time.monotonic() + ci.START_TIMEOUT
    pr = ci.read_pr(nwo, number, head, deadline)
    current = {r["id"]: r for r in ci.discover(nwo, number, head, pr, deadline)}
    for run_id in selected:
        target = eligible[run_id]
        if run_id not in current or {**ci.tracking(current[run_id]), "jobs": target["jobs"]} != target:
            raise QueryError(f"Actions run {run_id} changed since triage. Nothing was retried.")
    for run_id in selected:
        run = query(["api", f"repos/{nwo}/actions/runs/{run_id}"], deadline)
        if not isinstance(run, dict):
            raise QueryError("Could not verify the requested Actions run.")
        ci.validate_run(run)
        if (run["id"] != run_id or ci.tracking(run) != ci.tracking(current[run_id])
                or run["status"] != "completed" or run["conclusion"] not in ("failure", "timed_out")):
            raise QueryError(f"Actions run {run_id} is no longer the failed attempt you selected.")
        ci.read_pr(nwo, number, head, deadline)
        # Never blindly resend a mutation whose outcome is uncertain.
        result = command(["api", f"repos/{nwo}/actions/runs/{run_id}/rerun-failed-jobs", "--method", "POST"], deadline)
        if result.returncode:
            raise QueryError(f"Could not confirm the failed-job retry for run {run_id}. Check Actions before retrying.")
        tracked[run_id] = {**ci.tracking(run, "rerun"), "retry_jobs": [job["name"] for job in eligible[run_id]["jobs"]]}
    return {**start, "runs": list(tracked.values()), "run_ids": list(tracked), "saved": decisions["saved"]}


if __name__ == "__main__":
    try:
        result = retry(*sys.argv[1:], **json.load(sys.stdin))
    except QueryError as exc:
        result = ci.fatal(str(exc))
    except (ValueError, KeyError, TypeError, AttributeError):
        result = ci.fatal("Cannot verify CI retry data. Check Actions before retrying.")
    print(json.dumps(result))

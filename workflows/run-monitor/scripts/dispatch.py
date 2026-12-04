#!/usr/bin/env python3
"""Hand queued problems to detached run-issue runs, so the monitor keeps polling.

For each queued problem, while fewer than `max_open_issues` run-issue runs
are open:

1. already filed on GitHub (found by fingerprint)? close it, no tokens;
2. build the redacted evidence bundle and the case files;
3. ask a decision model (experimental, under a second, no chat session)
   what the redacted evidence shows; a confident environment problem or
   noise, or a bug in a private workflow (never filed), is closed here.
   Skipped for engine bugs the supervisor handed over;
4. otherwise launch `run-issue` in the background (`conductor run --web-bg`).
   It analyzes the case, drafts the issue and waits at its own gate for as
   long as you take; poll notices when it ends without a decision.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess

from common import case_dir, emit, load_state, read_stdin_json, save_state, state_lock, to_iso, utc_now
import decide
from prepare import build_case, existing_issue, next_case

LAUNCH_TIMEOUT = 120
TRIAGE_CONFIDENT = 0.85
VERDICTS = {
    "engine": "A defect in the workflow engine itself (engine, providers, CLI, schema validation, routing, events) "
              "that other workflows could hit",
    "workflow": "A defect in the workflow's own YAML, prompts or scripts",
    "environment": "Local setup, credentials, network, rate limits, a provider outage, a missing tool, or anything "
                   "specific to this machine",
    "noise": "Expected behavior, a one-off model quirk with nothing to fix, or too little evidence to act on",
}

_DASHBOARD_RE = re.compile(r"Dashboard:\s*(https?://\S+)")
_RUN_ID_LOG_RE = re.compile(r"-([0-9a-fA-F]{6,16})\.bg\.(?:stderr|stdout)\.log\b")
_RUN_ID_TEXT_RE = re.compile(r"\brun[_\s-]?id[:=\s]+([0-9a-fA-F]{6,16})\b", re.IGNORECASE)


def parse_launch_output(text: str) -> dict[str, str]:
    url = _DASHBOARD_RE.search(text)
    run = _RUN_ID_LOG_RE.search(text) or _RUN_ID_TEXT_RE.search(text)
    return {"dashboard_url": url.group(1).strip() if url else "", "run_id": run.group(1) if run else ""}


def open_issue_runs(state: dict) -> int:
    return sum(1 for sig in state["signatures"].values() if sig.get("status") == "analyzing")


def triage(case: dict, model: str) -> dict:
    """{verdict, probability, model} from the decision model, or {} when it is off, unavailable or unsure."""
    if not model:
        return {}
    result = decide.ask([{"id": "case", "context": decide.context(case["bundle"][:20000]),
                          "questions": [decide.choice("verdict", "What does this redacted evidence from a failed or "
                                                                 "misbehaving workflow run show?", VERDICTS)]}], model)
    answer = ((result.get("answers") or {}).get("case") or {}).get("verdict") or {}
    if not result["ok"] or not answer.get("value"):
        return {}
    probability = next((p["probability"] for p in answer.get("probabilities") or [] if p.get("value") == answer["value"]), 0.0)
    return {"verdict": answer["value"], "probability": probability, "model": result.get("model") or model}


def closes(case: dict, verdict: dict) -> str:
    """Why the decision model's verdict closes the case here, or "" to hand it to run-issue."""
    if not verdict or verdict["probability"] < TRIAGE_CONFIDENT:
        return ""
    label = f"{verdict['model']}: {verdict['verdict']} ({round(verdict['probability'] * 100)}%)"
    if verdict["verdict"] in ("environment", "noise"):
        return label
    if verdict["verdict"] == "workflow" and not case.get("public"):
        return f"{label}; a bug in a private workflow is never filed"
    return ""


def build_command(cfg: dict, fp: str) -> list[str]:
    inputs = {
        "fingerprint": fp,
        "state_file": cfg["state_file"],
        "engine_repo": cfg["engine_repo"],
        "workflows_repo": cfg["workflows_repo"],
        "engine_dir": cfg.get("engine_dir") or "",
        "registry_root": cfg.get("registry_root") or "",
        "conductor_version": cfg.get("conductor_version") or "",
        "autopilot": "true" if cfg.get("autopilot") else "false",
    }
    command = ["conductor", "run", str(cfg["issue_workflow"]), "--web-bg"]
    for key, value in inputs.items():
        command += ["--input", f"{key}={value}"]
    return command


def launch(cfg: dict, fp: str, *, runner=subprocess.run) -> dict:
    """Start a run-issue run. Returns {run_id, dashboard_url} or {error}."""
    cwd = cfg.get("registry_root") or str(Path.home())
    try:
        proc = runner(build_command(cfg, fp), capture_output=True, text=True, timeout=LAUNCH_TIMEOUT,
                      cwd=cwd if Path(cwd).is_dir() else str(Path.home()), env=dict(os.environ))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": f"could not launch run-issue: {exc}"}
    if proc.returncode != 0:
        return {"error": f"run-issue exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-300:]}"}
    return parse_launch_output(f"{proc.stdout}\n{proc.stderr}")


def update(state_path: Path, fp: str, outcome: str, **fields: object) -> None:
    with state_lock(state_path):
        state = load_state(state_path)
        state["signatures"].setdefault(fp, {}).update(fields)
        state["history"].append({"at": to_iso(utc_now()), "fingerprint": fp, "outcome": outcome,
                                 **{k: v for k, v in fields.items() if k in ("issue_url", "run_id", "reason")}})
        save_state(state_path, state)


def requeue(state_path: Path, fp: str) -> None:
    with state_lock(state_path):
        state = load_state(state_path)
        state["signatures"][fp]["status"] = "queued"
        if fp not in state["queue"]:
            state["queue"].insert(0, fp)
        save_state(state_path, state)


def main(runner=subprocess.run) -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg["state_file"]))
    repos = [cfg["engine_repo"], cfg["workflows_repo"]]
    cap = int(cfg.get("max_open_issues") or 0)
    launched, closed, dismissed, errors = [], [], [], []
    while True:
        with state_lock(state_path):
            state = load_state(state_path)
            if cap and open_issue_runs(state) >= cap:
                break
            fp, sig = next_case(state)
            if fp:
                sig["status"] = "analyzing"
                sig.pop("run_id", None)
                sig["spawned_at"] = to_iso(utc_now())
            save_state(state_path, state)
        if not fp:
            break

        url = existing_issue(fp, repos)
        if url:
            update(state_path, fp, "already_filed", status="filed", issue_url=url)
            closed.append(url)
            continue
        try:
            case = build_case(cfg, fp, sig)
        except Exception as exc:  # noqa: BLE001 - park the case and keep going
            update(state_path, fp, "error", status="error", error=f"{type(exc).__name__}: {exc}")
            errors.append(f"could not prepare {fp}: {type(exc).__name__}: {exc}")
            continue

        reason = "" if sig.get("handoff") else closes(case, triage(case, str(cfg.get("decision_model") or "")))
        if reason:
            update(state_path, fp, "dismissed", status="dismissed", reason=reason, verdict="triage")
            shutil.rmtree(case_dir(state_path, fp), ignore_errors=True)
            dismissed.append(f"{case['kind']} in {case['workflow_label']} ({reason})")
            continue

        started = launch(cfg, fp, runner=runner)
        if started.get("error"):
            requeue(state_path, fp)
            errors.append(started["error"])
            break  # the next poll tries again
        with state_lock(state_path):
            state = load_state(state_path)
            record = state["signatures"][fp]
            if record.get("status") == "analyzing":  # a fast run may have closed it already
                record.update(run_id=started["run_id"], dashboard_url=started["dashboard_url"],
                              spawns=int(record.get("spawns") or 0) + 1)
            state["history"].append({"at": to_iso(utc_now()), "fingerprint": fp, "outcome": "issue_run_started",
                                     "run_id": started["run_id"]})
            save_state(state_path, state)
        launched.append(f"{case['kind']} in {case['workflow_label']} → {started['dashboard_url'] or started['run_id']}")

    with state_lock(state_path):
        state = load_state(state_path)
    parts = [f"started {len(launched)} run-issue run(s)" if launched else "",
             f"closed {len(closed)} already filed" if closed else "",
             f"dismissed {len(dismissed)} by decision model" if dismissed else "",
             f"{len(state['queue'])} still queued" if state["queue"] else ""]
    emit({
        "ok": not errors,
        "launched": launched,
        "already_filed": closed,
        "dismissed": dismissed,
        "open_issues": open_issue_runs(state),
        "queued": len(state["queue"]),
        "error": "; ".join(errors),
        "health": {"status": "degraded" if errors else "ok", "issues": errors[:3]},
        "summary": ("Dispatch: " + "; ".join(p for p in parts if p) + "." if any(parts) else "Dispatch: nothing to do.")
                   + (f" Errors: {'; '.join(errors)[:300]}" if errors else ""),
    })


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Hand queued problems to detached run-issue runs, so the monitor keeps polling.

Two steps around the workflow's `classify` decision step:

`dispatch.py pick` (the `pick` step), when fewer than `max_open_issues`
run-issue runs are open, takes up to PICK_MAX queued problems:
1. already filed on GitHub (found by fingerprint)? close it, no tokens;
2. build the redacted evidence bundle and the case files;
3. hand the bundle to `classify`, which asks a Copilot decision model
   (experimental, under a second, no chat session) what the redacted
   evidence shows. Engine bugs the supervisor handed over skip it.

`dispatch.py launch` (the `dispatch` step) then closes the cases the
decision model is sure about (an environment problem or noise, or a bug in a
private workflow, which is never filed) and launches `run-issue` in the
background (`conductor run --web-bg`) for the rest, up to `max_open_issues`;
any beyond that go back to the front of the queue. Each run-issue run
analyzes its case, drafts the issue and waits at its own gate for as long as
you take; poll notices when it ends without a decision.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from common import case_dir, emit, load_state, read_stdin_json, save_state, state_lock, to_iso, utc_now
from prepare import build_case, existing_issue, next_case

LAUNCH_TIMEOUT = 120
TRIAGE_CONFIDENT = 0.85
# Bundles longer than this are cut before the decision model sees them.
CONTEXT_CHARS = 20000
# The classify step counts one workflow iteration per case, so one round takes
# at most this many; the rest wait for the next poll.
PICK_MAX = 10

_DASHBOARD_RE = re.compile(r"Dashboard:\s*(https?://\S+)")
_RUN_ID_LOG_RE = re.compile(r"-([0-9a-fA-F]{6,16})\.bg\.(?:stderr|stdout)\.log\b")
_RUN_ID_TEXT_RE = re.compile(r"\brun[_\s-]?id[:=\s]+([0-9a-fA-F]{6,16})\b", re.IGNORECASE)


def parse_launch_output(text: str) -> dict[str, str]:
    url = _DASHBOARD_RE.search(text)
    run = _RUN_ID_LOG_RE.search(text) or _RUN_ID_TEXT_RE.search(text)
    return {"dashboard_url": url.group(1).strip() if url else "", "run_id": run.group(1) if run else ""}


def open_issue_runs(state: dict) -> int:
    return sum(1 for sig in state["signatures"].values() if sig.get("status") == "analyzing")


def verdict_from(decision: dict, model: str) -> dict:
    """{verdict, probability, model} from one classify answer, or {} when it failed or is missing."""
    answer = (decision or {}).get("verdict") or {}
    value = answer.get("value")
    if not (decision or {}).get("ok") or not value:
        return {}
    probability = float((answer.get("probabilities") or {}).get(value) or 0.0)
    return {"verdict": value, "probability": probability, "model": decision.get("model") or model}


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
        "decision_model": str(cfg.get("decision_model") or "").strip(),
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


def pick() -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg["state_file"]))
    repos = [cfg["engine_repo"], cfg["workflows_repo"]]
    cap = int(cfg.get("max_open_issues") or 0)
    ask = bool(str(cfg.get("decision_model") or "").strip())
    picked, triage, closed, errors = [], [], [], []
    with state_lock(state_path):
        if cap and open_issue_runs(load_state(state_path)) >= cap:
            emit({"ok": True, "cases": [], "triage": [], "already_filed": [], "error": "",
                  "summary": "Dispatch: every run-issue slot is taken."})
    while len(picked) < PICK_MAX:
        with state_lock(state_path):
            state = load_state(state_path)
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
        picked.append({"fp": fp, "kind": case["kind"], "workflow_label": case["workflow_label"],
                       "public": bool(case.get("public")), "handoff": bool(sig.get("handoff"))})
        if ask and not sig.get("handoff"):
            triage.append({"fp": fp, "context": case["bundle"][:CONTEXT_CHARS]})
    emit({"ok": not errors, "cases": picked, "triage": triage, "already_filed": closed, "error": "; ".join(errors),
          "summary": f"Dispatch: picked {len(picked)} case(s), {len(triage)} for the decision model."})


def launch_all(cfg: dict, picked: list[dict], answers: dict, runner=subprocess.run) -> dict:
    state_path = Path(str(cfg["state_file"]))
    cap = int(cfg.get("max_open_issues") or 0)
    model = str(cfg.get("decision_model") or "")
    launched, dismissed, errors = [], [], []
    child_run_ids = []
    waiting = []
    for case in picked:
        reason = "" if case.get("handoff") else closes(case, verdict_from(answers.get(case["fp"]) or {}, model))
        if reason:
            update(state_path, case["fp"], "dismissed", status="dismissed", reason=reason, verdict="triage")
            shutil.rmtree(case_dir(state_path, case["fp"]), ignore_errors=True)
            dismissed.append(f"{case['kind']} in {case['workflow_label']} ({reason})")
        else:
            waiting.append(case)
    if answers and not any(a.get("ok") for a in answers.values()):
        unavailable = sorted({str(a.get("error_kind") or "failed") for a in answers.values()})
        errors.append(f"decision model unavailable ({', '.join(unavailable)}); run-issue analyzes every case")

    with state_lock(state_path):
        state = load_state(state_path)
    mine = {case["fp"] for case in waiting}
    running = sum(1 for fp, sig in state["signatures"].items() if sig.get("status") == "analyzing" and fp not in mine)
    while waiting and not (cap and running >= cap):
        case = waiting[0]
        started = launch(cfg, case["fp"], runner=runner)
        if started.get("error"):
            errors.append(started["error"])
            break  # the next poll tries again
        waiting.pop(0)
        running += 1
        with state_lock(state_path):
            state = load_state(state_path)
            record = state["signatures"][case["fp"]]
            if record.get("status") == "analyzing":  # a fast run may have closed it already
                record.update(run_id=started["run_id"], dashboard_url=started["dashboard_url"],
                              spawns=int(record.get("spawns") or 0) + 1)
            state["history"].append({"at": to_iso(utc_now()), "fingerprint": case["fp"], "outcome": "issue_run_started",
                                     "run_id": started["run_id"]})
            save_state(state_path, state)
        if started["run_id"]:
            child_run_ids.append(started["run_id"])
        launched.append(f"{case['kind']} in {case['workflow_label']} → {started['dashboard_url'] or started['run_id']}")
    for case in reversed(waiting):
        requeue(state_path, case["fp"])
    return {"launched": launched, "child_run_ids": child_run_ids, "dismissed": dismissed, "errors": errors}


def main(runner=subprocess.run) -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg["state_file"]))
    chosen = cfg.get("pick") or {}
    answers = {str(k): v for k, v in (cfg.get("answers") or {}).items() if isinstance(v, dict)}
    result = launch_all(cfg, list(chosen.get("cases") or []), answers, runner=runner)
    launched, dismissed = result["launched"], result["dismissed"]
    closed = list(chosen.get("already_filed") or [])
    errors = [e for e in [chosen.get("error") or "", *result["errors"]] if e]

    with state_lock(state_path):
        state = load_state(state_path)
    parts = [f"started {len(launched)} run-issue run(s)" if launched else "",
             f"closed {len(closed)} already filed" if closed else "",
             f"dismissed {len(dismissed)} by decision model" if dismissed else "",
             f"{len(state['queue'])} still queued" if state["queue"] else ""]
    emit({
        "ok": not errors,
        "launched": launched,
        "child_run_ids": result["child_run_ids"],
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
    pick() if sys.argv[1:2] == ["pick"] else main()

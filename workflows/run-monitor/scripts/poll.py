#!/usr/bin/env python3
"""One monitor pass: scan Conductor runs and queue new problems.

conductor-service schedules the passes. Token-free. Finished runs are read
once; live runs are re-read every pass for stalls and tool loops. Each
problem is fingerprinted so a recurrence bumps a counter instead of reaching
the analyst again.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

from common import (
    emit,
    load_state,
    parse_iso,
    pid_alive,
    read_stdin_json,
    run_alive,
    save_state,
    state_lock,
    supervisor_state,
    to_iso,
    utc_now,
)
from detect import (
    RunLog,
    detect_crash,
    detect_engine_tracebacks,
    detect_finished,
    detect_live,
    fingerprint,
    normalize_message,
    parse_log,
    update_baselines,
)

ABANDON_AFTER_SECONDS = 7 * 86400
BACKLOG_WARNING = 20
# A run-issue run gets this long to register before a missing run counts as lost.
LAUNCH_GRACE_SECONDS = 180
# Cases whose run-issue run ended without a decision this many times are parked.
MAX_ISSUE_RUNS = 2
MAX_OCCURRENCES = 5
MAX_COST_NOTICES = 5
# Statuses that a recurrence puts back in the queue. Everything else (queued,
# analyzing, filed, dismissed, muted, blocked) only bumps the counter.
REQUEUE_ON_RECURRENCE = ("new", "skipped", "error")
# Detectors for a run that failed or died; a supervisor's engine hand-off is one of these, never a
# cost outlier or schema repair the same run also produced. supervisor-monitor keeps the same list.
HANDOFF_KINDS = ("step_failed", "workflow_failed", "engine_traceback", "crashed", "stalled")


def registered_runs() -> dict[str, int]:
    """Event-log path -> PID for background runs in Conductor's run registry."""
    found: dict[str, int] = {}
    for entry in (Path.home() / ".conductor" / "runs").glob("*.json"):
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and isinstance(data.get("event_log_path"), str):
            found[os.path.realpath(data["event_log_path"])] = data.get("pid")
    return found


def record_occurrence(state: dict, occ: dict, now_iso: str, *, queue: bool) -> tuple[str, bool]:
    """Fold an occurrence into its signature. Returns the fingerprint and whether it was queued."""
    fp = fingerprint(occ)
    seen = to_iso(datetime.fromtimestamp(occ["timestamp"], timezone.utc)) if occ.get("timestamp") else now_iso
    sig = state["signatures"].setdefault(fp, {
        "status": "new",
        "kind": occ["kind"],
        "workflow": occ["workflow"],
        "step": occ["step"],
        "error_type": occ["error_type"],
        "shape": normalize_message(str(occ.get("message", ""))),
        "first_seen": seen,
        "count": 0,
        "runs": [],
        "occurrences": [],
    })
    sig["count"] = int(sig.get("count") or 0) + 1
    sig["first_seen"] = min(sig.get("first_seen") or seen, seen)
    sig["last_seen"] = max(sig.get("last_seen") or seen, seen)
    if occ["run_key"] not in sig["runs"]:
        sig["runs"] = (sig["runs"] + [occ["run_key"]])[-50:]
    sig["occurrences"] = (sig["occurrences"] + [occ])[-MAX_OCCURRENCES:]
    # Failures and loops have their own fingerprints, even in the same run.
    if occ["kind"] == "cost_outlier":
        if sig["status"] in REQUEUE_ON_RECURRENCE:
            sig["status"] = "reported"
        return fp, False
    queued = False
    if queue and sig["status"] in REQUEUE_ON_RECURRENCE:
        sig["status"] = "queued"
        if fp not in state["queue"]:
            state["queue"].append(fp)
        queued = True
    return fp, queued


def scan(state: dict, cfg: dict, *, now: float, baseline_only: bool) -> list[dict]:
    """Inspect every event log and return the new occurrences, recording runs as they finish."""
    log_dir = Path(cfg["log_dir"])
    ignore = set(cfg.get("ignore_workflows") or [])
    registry = registered_runs()
    now_iso = to_iso(utc_now())
    found: list[dict] = []
    for path in sorted(log_dir.glob("*.events.jsonl")):
        rec = state["runs"].setdefault(path.name, {"finished": False, "flagged": [], "seen_at": now_iso})
        if rec.get("finished"):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        run: RunLog = parse_log(path)
        registered = os.path.realpath(path) in registry
        alive = pid_alive(registry.get(os.path.realpath(path), run.system.get("pid")))
        if not run.workflow or run.workflow in ignore:
            rec["finished"] = bool(run.terminal) or not alive
            continue

        if run.terminal:
            occs = [] if baseline_only else detect_finished(
                run, baselines=state["baselines"], engine_dir=cfg.get("engine_dir", ""),
                loop_threshold=int(cfg.get("loop_threshold") or 0),
                cost_factor=float(cfg.get("cost_outlier_factor") or 0),
                min_cost=float(cfg.get("min_outlier_cost") or 0),
                min_samples=int(cfg.get("baseline_samples") or 0),
            )
            update_baselines(run, state["baselines"])
            rec["finished"] = True
        elif alive:
            occs = [] if baseline_only else detect_live(
                run, now=now, stall_after=int(cfg.get("stall_after_seconds") or 0),
                loop_threshold=int(cfg.get("loop_threshold") or 0),
            )
        else:
            stale = now - (run.last_ts or mtime) > ABANDON_AFTER_SECONDS
            occs = [] if baseline_only or stale or not registered else [
                *detect_crash(run), *detect_engine_tracebacks(run, cfg.get("engine_dir", "")),
            ]
            rec["finished"] = True

        for occ in occs:
            if occ["key"] in rec["flagged"]:
                continue
            rec["flagged"].append(occ["key"])
            found.append(occ)
    return found


def summarize(found: list[dict], queued: int, waiting: int) -> str:
    if not found:
        return f"No new problems; {waiting} case(s) queued."
    kinds: dict[str, int] = {}
    for occ in found:
        kinds[occ["kind"]] = kinds.get(occ["kind"], 0) + 1
    detail = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()))
    lines = [f"{len(found)} new occurrence(s) ({detail}); {queued} newly queued, {waiting} waiting."]
    costs = [occ for occ in found if occ["kind"] == "cost_outlier"]
    costs.sort(key=lambda occ: occ["details"]["cost_usd"], reverse=True)
    for occ in costs[:MAX_COST_NOTICES]:
        data = occ["details"]
        step = " ".join(f"{occ['workflow']} / {occ['step']}".split())[:120]
        run = f" (run {occ['run_id'][:64]})" if occ.get("run_id") else ""
        lines.append(f"Cost notice: {step}{run}: ${data['cost_usd']:.2f} vs ${data['median_usd']:.2f} "
                     f"median over {data['samples']} prior samples.")
    if len(costs) > MAX_COST_NOTICES:
        lines.append(f"{len(costs) - MAX_COST_NOTICES} more cost notice(s) in findings.")
    return "\n".join(lines)


def reconcile_issue_runs(state: dict, now, alive=run_alive) -> tuple[int, list[str]]:
    """Requeue cases whose run-issue run ended without closing them. Returns (still open, notes)."""
    open_runs, notes = 0, []
    for fp, sig in state["signatures"].items():
        if sig.get("status") != "analyzing":
            continue
        started = parse_iso(sig.get("spawned_at"))
        young = started is not None and (now - started).total_seconds() < LAUNCH_GRACE_SECONDS
        if young or (sig.get("run_id") and alive(str(sig["run_id"]))):
            open_runs += 1
            continue
        if sig.get("kind") == "cost_outlier":
            sig["status"] = "reported"
            notes.append(f"{fp} cost notice retained; lost investigation not retried")
        elif int(sig.get("spawns") or 0) >= MAX_ISSUE_RUNS:
            sig.update(status="error", reason=f"run-issue ended {sig.get('spawns')} times without a decision")
            notes.append(f"{fp} parked: its run-issue run ended without a decision twice")
        else:
            sig["status"] = "queued"
            if fp not in state["queue"]:
                state["queue"].insert(0, fp)
            notes.append(f"{fp} requeued: its run-issue run ended without a decision")
        state["history"].append({"at": to_iso(now), "fingerprint": fp, "outcome": "issue_run_lost",
                                 "run_id": sig.get("run_id", "")})
    # Drain old cost-only backlog without disturbing live investigations.
    for fp in list(state["queue"]):
        sig = state["signatures"].get(fp, {})
        if sig.get("kind") == "cost_outlier":
            state["queue"].remove(fp)
            if sig.get("status") == "queued":
                sig["status"] = "reported"
                notes.append(f"{fp} cost outlier recorded without further investigation")
    return open_runs, notes


def handoff_matches(sig: dict, log: str, handoff: dict) -> bool:
    """Is this case the failure the supervisor handed over? Same run, a failure detector, same step."""
    return (log in (sig.get("runs") or []) and sig.get("kind") in HANDOFF_KINDS
            and (not handoff.get("step") or sig.get("step") == handoff["step"]))


def adopt_handoffs(state: dict, handoffs: dict, now) -> list[str]:
    """Take the engine bugs the supervisor left here (keyed by event log).

    Such a case is never handed back to it, and one this monitor already
    closed without filing it or asking you, before the hand-off arrived, is
    reopened once. The supervisor checks that each one is filed or put to you.
    """
    engine = {log: h for log, h in handoffs.items() if isinstance(h, dict) and h.get("verdict") == "engine"}
    notes = []
    for fp, sig in state["signatures"].items():
        match = next((h for log, h in engine.items() if handoff_matches(sig, log, h)), None)
        if sig.get("handoff") or match is None:
            continue
        sig["handoff"] = "engine"
        sig["handoff_reason"] = str(match.get("reason") or "")[:1500]
        if sig.get("status") in ("dismissed", "blocked", "error"):
            sig["status"] = "queued"
            for key in ("reason", "verdict"):
                sig.pop(key, None)
            if fp not in state["queue"]:
                state["queue"].insert(0, fp)
            state["history"].append({"at": to_iso(now), "fingerprint": fp, "outcome": "handoff_requeued"})
            notes.append(f"{fp} reopened: the supervisor judged it an engine bug")
    return notes


def health(queued: int) -> dict:
    """Degraded when cases pile up faster than they are analyzed."""
    issues = [f"{queued} problems are waiting for analysis"] if queued > BACKLOG_WARNING else []
    return {"status": "degraded" if issues else "ok", "issues": issues}


def main() -> None:
    """One scan per run: conductor-service decides when a pass runs."""
    cfg = read_stdin_json()
    state_path = Path(str(cfg.get("state_file") or ""))
    dry_run = bool(cfg.get("dry_run"))

    try:
        with state_lock(state_path):
            state = load_state(state_path)
            # A dry run persists nothing, so it inspects existing runs rather than baselining them.
            baseline_only = not state["initialized_at"] and not cfg.get("catch_up") and not dry_run
            found = scan(state, cfg, now=time.time(), baseline_only=baseline_only)
            # run-issue runs outlive the pass that launched them, so they are checked on every pass.
            open_runs, lost = reconcile_issue_runs(state, utc_now()) if not dry_run else (0, [])
            now_iso = to_iso(utc_now())
            queued, findings = 0, []
            for occ in found:
                fp, was_queued = record_occurrence(state, occ, now_iso, queue=not dry_run)
                queued += was_queued
                finding = {"fingerprint": fp, "kind": occ["kind"], "workflow": occ["workflow"],
                           "step": occ["step"], "error_type": occ["error_type"],
                           "status": state["signatures"][fp]["status"]}
                if occ["kind"] == "cost_outlier":
                    finding.update(run_id=occ["run_id"], cost_usd=occ["details"]["cost_usd"],
                                   median_usd=occ["details"]["median_usd"], samples=occ["details"]["samples"])
                findings.append(finding)
            handed = adopt_handoffs(state, supervisor_state().get("handoffs") or {}, utc_now()) if not dry_run else []
            state["initialized_at"] = state["initialized_at"] or now_iso
            state["last_poll_at"] = now_iso
            state["consecutive_errors"] = 0
            if not dry_run:
                save_state(state_path, state)
        summary = summarize(found, queued, len(state["queue"]))
        if open_runs:
            summary += f" {open_runs} run-issue run(s) open."
        if lost or handed:
            summary += " " + "; ".join(lost + handed) + "."
        if baseline_only:
            summary = "Baselined existing runs; only runs from now on are analyzed."
        if dry_run:
            summary = "[dry-run] " + summary + " Nothing was queued."
        emit({
            "ok": True,
            "queued": 0 if dry_run else len(state["queue"]),
            "new_findings": findings,
            "open_issues": open_runs,
            "dispatch_ready": not dry_run and bool(state["queue"])
                              and (not int(cfg.get("max_open_issues") or 0) or open_runs < int(cfg["max_open_issues"])),
            "consecutive_errors": 0,
            "health": health(len(state["queue"])),
            "summary": summary,
        })
    except Exception as exc:  # noqa: BLE001 - every failure is reported, and fails the pass
        with state_lock(state_path):
            state = load_state(state_path)
            errors = int(state.get("consecutive_errors") or 0) + 1
            state["consecutive_errors"] = errors
            state["last_poll_at"] = to_iso(utc_now())
            save_state(state_path, state)
        emit({"ok": False, "queued": 0, "new_findings": [], "consecutive_errors": errors,
              "error": f"{type(exc).__name__}: {exc}",
              "summary": f"Scan failed ({errors} in a row): {exc}"})


if __name__ == "__main__":
    main()

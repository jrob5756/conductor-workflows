#!/usr/bin/env python3
"""Decide where a drafted issue goes and block it if it carries personal or local data.

Leaks are reported by kind ("email address"), never by value, so the report
can go back to the analyst for another draft. Three leaky drafts in a row
block the case.

`leak_check.py semantic` reads the answer of run-issue's `semantic_check`
decision step, which asks a decision model whether a draft the pattern scan
passed still reveals something personal or private (a name, an internal
project, a customer...). A flagged draft goes back to the analyst the same
way, by kind only, and counts toward the same three drafts.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

from common import case_dir, emit, load_state, parse_iso, read_stdin_json, save_state, state_lock, supervisor_state, to_iso, utc_now, write_private
from redact import find_leaks

MAX_ATTEMPTS = 3
FILEABLE = ("engine", "workflow")
# service-monitor runs as scheduled passes: hourly at the sparsest, and one
# pass can spend up to its 4h pass_timeout on a fix before the next starts.
# Its last_poll_at is written as a pass starts, so allow both before treating
# it as gone.
SUPERVISOR_FRESH_SECONDS = 5 * 3600
# A draft is about to be posted publicly, and a leak cannot be taken back,
# while a false alarm costs one more draft (three at most) or a human glance.
# So "more likely than not" already sends a draft back. Smoke tests put
# generic bug reports at 0-20% and drafts naming a person, codename,
# customer or host at 80% or more.
SEMANTIC_LEAK_THRESHOLD = 0.5
# Answer options of the semantic_check `kind` question, as the analyst is told them.
SEMANTIC_KINDS = {
    "person": "a person's name, username or handle",
    "internal_project": "an internal or confidential project, product, codename, team or company process",
    "customer": "a customer, client or partner organization",
    "private_location": "a private repository, an internal URL, or a machine or host name",
    "secret": "a password, token, key or other credential",
}


def handed_to_supervisor(workflow: str, *, path: Path | None = None, now=None) -> bool:
    """True when a running supervisor watches this workflow; it fixes such bugs locally instead."""
    state = supervisor_state(path)
    last = parse_iso(state.get("last_poll_at"))
    if last is None or ((now or utc_now()) - last).total_seconds() > SUPERVISOR_FRESH_SECONDS:
        return False
    return bool(workflow) and workflow in (state.get("watch") or [])


def handed_over_verdict(verdict: str, *, public: bool) -> str:
    """Where a supervisor's engine hand-off is filed: a public workflow bug the analyst found, else the engine."""
    return verdict if verdict == "engine" or (verdict == "workflow" and public) else "engine"


def check(draft: dict, removed: dict[str, str], *, public: bool, engine_repo: str, workflows_repo: str) -> dict:
    """Pure decision for one draft: target repository, problems and leaks."""
    verdict = str(draft.get("verdict") or "")
    title = str(draft.get("title") or "").strip()
    body = str(draft.get("body") or "").strip()
    duplicate = str(draft.get("duplicate_of") or "").strip()
    problems: list[str] = []
    target = ""
    if verdict == "engine":
        target = engine_repo
    elif verdict == "workflow":
        target = workflows_repo if public else ""
    if verdict not in FILEABLE:
        problems.append(f"verdict '{verdict}' is not fileable")
    elif not target:
        problems.append("a bug in a private workflow is not filed publicly")
    if target and duplicate and not re.fullmatch(
            rf"https://github\.com/{re.escape(target)}/issues/\d+", duplicate, re.IGNORECASE):
        problems.append(f"duplicate_of must be an issue URL in {target}")
    if not title or len(title) > 120:
        problems.append("title must be 1-120 characters")
    if len(body) < 40:
        problems.append("body is too short to be useful")
    leaks = find_leaks("\n".join([title, body, duplicate]), removed, allowed_repos=[engine_repo, workflows_repo])
    return {"target_repo": target, "problems": problems, "leaks": leaks,
            "action": "comment" if duplicate else "create", "duplicate_of": duplicate}


def close_case(state_path: Path, fp: str, outcome: str, reason: str) -> None:
    with state_lock(state_path):
        state = load_state(state_path)
        state["signatures"][fp].update(status=outcome, reason=reason)
        state["history"].append({"at": to_iso(utc_now()), "fingerprint": fp, "outcome": outcome})
        save_state(state_path, state)


def semantic_review(decision: dict, check: dict, *, threshold: float = SEMANTIC_LEAK_THRESHOLD) -> dict:
    """Pure decision for one semantic_check answer on a draft leak_check passed (its output is `check`)."""
    attempt, max_attempts = int(check.get("attempt") or 0), int(check.get("max_attempts") or MAX_ATTEMPTS)
    base = {"case_id": check.get("case_id", ""), "attempt": attempt, "max_attempts": max_attempts}
    probability = ((decision or {}).get("private") or {}).get("probability")
    if not (decision or {}).get("ok") or not isinstance(probability, (int, float)):
        # Not available: the pattern scan already passed, so carry on exactly as without it.
        reason = str((decision or {}).get("error_kind") or "failed")
        return {**base, "available": False, "flagged": False, "retry": False, "blocked": False,
                "auto_file": bool(check.get("auto_file")), "auto_skip": bool(check.get("auto_skip")),
                "probability": None, "kind": "", "kind_text": "", "label": f"unavailable ({reason})"}
    percent = f"{round(probability * 100)}%"
    if probability < threshold:
        return {**base, "available": True, "flagged": False, "retry": False, "blocked": False,
                "auto_file": bool(check.get("auto_file")), "auto_skip": bool(check.get("auto_skip")),
                "probability": probability, "kind": "", "kind_text": "", "label": f"clear ({percent})"}
    kind = str(((decision.get("kind") or {}).get("value")) or "")
    kind = kind if kind in SEMANTIC_KINDS else "none"
    kind_text = SEMANTIC_KINDS.get(kind, "something personal or private")
    retry = attempt < max_attempts
    return {**base, "available": True, "flagged": True, "retry": retry, "blocked": not retry,
            "auto_file": False, "auto_skip": False, "probability": probability, "kind": kind,
            "kind_text": kind_text, "label": f"flagged, likely {kind_text} ({percent})"}


def semantic_main() -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg["state_file"]))
    fp = str(cfg["fingerprint"])
    result = semantic_review(cfg.get("decision") or {}, cfg.get("check") or {})
    if result["blocked"]:
        close_case(state_path, fp, "blocked", f"semantic leak check: {result['label']}")
    else:
        with state_lock(state_path):
            state = load_state(state_path)
            state["signatures"].setdefault(fp, {})["semantic_check"] = result["label"]
            if not result["available"]:
                # Nobody may read the gate (autopilot), so keep a trace that only the pattern scan ran.
                state["history"].append({"at": to_iso(utc_now()), "fingerprint": fp,
                                         "outcome": "semantic_check_unavailable", "reason": result["label"]})
            save_state(state_path, state)
    summary = f"Semantic leak check {result['label']}."
    if result["flagged"]:
        summary = (f"Draft rejected (attempt {result['attempt']}/{result['max_attempts']}): semantic leak check "
                   f"{result['label']}." + (" Case closed." if result["blocked"] else " Asking for a new draft."))
    emit({"ok": True, **result, "summary": summary})


def main() -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg["state_file"]))
    fp = str(cfg["fingerprint"])
    folder = case_dir(state_path, fp)
    case = json.loads((folder / "case.json").read_text(encoding="utf-8"))
    removed_file = folder / "removed.json"
    removed = json.loads(removed_file.read_text(encoding="utf-8")) if removed_file.is_file() else {}

    with state_lock(state_path):
        from_supervisor = bool(load_state(state_path)["signatures"].get(fp, {}).get("handoff"))
    draft = cfg.get("draft") or {}
    if from_supervisor:
        draft = {**draft, "verdict": handed_over_verdict(str(draft.get("verdict") or ""), public=bool(case.get("public")))}

    result = check(draft, removed, public=bool(case.get("public")),
                   engine_repo=cfg["engine_repo"], workflows_repo=cfg["workflows_repo"])
    case["attempts"] = int(case.get("attempts") or 0) + 1
    write_private(folder / "case.json", json.dumps(case, indent=2))

    # An engine bug the supervisor handed over is never handed back to it.
    if (str(draft.get("verdict") or "") == "workflow" and not from_supervisor
            and handed_to_supervisor(str(case.get("workflow") or ""))):
        result["problems"].append("handed to the supervisor, which fixes this workflow locally")
    private_workflow_bug = any(p.startswith(("a bug in a private workflow", "handed to the supervisor"))
                               for p in result["problems"])
    clean = not result["leaks"] and not result["problems"]
    retry = not clean and not private_workflow_bug and case["attempts"] < MAX_ATTEMPTS
    blocked = not clean and not retry
    if blocked:
        close_case(state_path, fp, "dismissed" if private_workflow_bug else "blocked",
                   "; ".join(result["problems"] + [f"leaked {k}" for k in result["leaks"]]))

    autopilot = bool(cfg.get("autopilot"))
    confident = str((cfg.get("draft") or {}).get("confidence") or "") in ("high", "medium")
    emit({
        "ok": True,
        "case_id": case["case_id"],
        "clean": clean,
        "retry": retry,
        "blocked": blocked,
        "semantic": clean and bool(str(cfg.get("decision_model") or "").strip()),
        "auto_file": clean and autopilot and confident,
        "auto_skip": clean and autopilot and not confident,
        "attempt": case["attempts"],
        "max_attempts": MAX_ATTEMPTS,
        **result,
        "summary": (
            f"Draft is clean; it would {result['action']} on {result['target_repo']}." if clean else
            f"Draft rejected (attempt {case['attempts']}/{MAX_ATTEMPTS}): "
            + "; ".join(result["problems"] + [f"contains {k}" for k in result["leaks"]])
            + (". Case closed." if blocked else ". Asking for a new draft.")
        ),
    })


if __name__ == "__main__":
    semantic_main() if sys.argv[1:2] == ["semantic"] else main()

#!/usr/bin/env python3
"""Pick up the case run-monitor handed to this run-issue run.

Emits the same fields run-monitor's prepare step used to, so the analyst,
leak check and gate read them unchanged. A case that is no longer waiting
for analysis (closed meanwhile, or taken by another run) ends the run.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from common import case_dir, emit, load_state, read_stdin_json, save_state, state_lock

NONE = {"ok": True, "has_case": False, "case_id": "", "fingerprint": "", "kind": "", "public_workflow": False,
        "workflow_label": "", "workflow_path": "", "occurrences": 0, "bundle": "", "handed_over": False}


def main() -> None:
    cfg = read_stdin_json()
    state_path = Path(os.path.expanduser(str(cfg["state_file"])))
    fp = str(cfg["fingerprint"])
    folder = case_dir(state_path, fp)
    try:
        case = json.loads((folder / "case.json").read_text(encoding="utf-8"))
        bundle = (folder / "bundle.md").read_text(encoding="utf-8")
    except (OSError, json.JSONDecodeError) as exc:
        emit({**NONE, "summary": f"No case files for {fp} ({type(exc).__name__}); nothing to do."})
    run_id = os.environ.get("CONDUCTOR_SELF_RUN_ID") or os.environ.get("CONDUCTOR_RUN_ID", "")
    with state_lock(state_path):
        state = load_state(state_path)
        sig = state["signatures"].get(fp) or {}
        mine = sig.get("status") == "analyzing" and (not sig.get("run_id") or not run_id or sig["run_id"] == run_id)
        if mine and run_id:
            sig["run_id"] = run_id
            save_state(state_path, state)
    if not mine:
        emit({**NONE, "summary": f"{fp} is {sig.get('status') or 'unknown'}, not waiting for this run; nothing to do."})
    emit({
        "ok": True,
        "has_case": True,
        "case_id": case["case_id"],
        "fingerprint": fp,
        "kind": case.get("kind", ""),
        "public_workflow": bool(case.get("public")),
        "workflow_label": case.get("workflow_label") or "a private workflow",
        "workflow_path": case.get("workflow_path", ""),
        "occurrences": int(case.get("occurrences") or 1),
        "bundle": bundle,
        "handed_over": bool(sig.get("handoff")),
        "summary": f"Analyzing {case.get('kind', 'a problem')} in {case.get('workflow_label')} ({fp}).",
    })


if __name__ == "__main__":
    main()

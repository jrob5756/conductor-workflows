#!/usr/bin/env python3
"""Close a case: file or comment on the GitHub issue, or record why nothing was filed.

Actions:
  file     create the issue (or comment on the duplicate) after one last leak check
  dismiss  the analyst found noise, an environment problem, or nothing fileable
  skip     the human passed for now; a recurrence asks again
  mute     the human never wants to hear about this signature again
  revise   the human wants another draft; stores the feedback for this case
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

from common import case_dir, emit, load_state, read_stdin_json, save_state, state_lock, to_iso, utc_now
from redact import find_leaks

WORKFLOW_URL = "https://github.com/jrob5756/conductor-workflows/tree/main/workflows/run-monitor"
STATUS = {"dismiss": "dismissed", "skip": "skipped", "mute": "muted", "file": "filed"}


def footer(fp: str, version: str, count: int) -> str:
    return (
        "\n\n---\n"
        f"<sub>Reported by the [run-monitor]({WORKFLOW_URL}) workflow from local run telemetry with personal "
        f"and local data removed. Conductor {version or 'unknown'} · seen {count} time(s) · "
        f"fingerprint `{fp}`</sub>\n"
    )


def gh(args: list[str], body: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(["gh", *args, "--body-file", "-"], input=body, capture_output=True,
                              text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def file_issue(cfg: dict, fp: str, sig: dict, removed: dict) -> dict:
    draft = cfg.get("draft") or {}
    check = cfg.get("check") or {}
    target = str(check.get("target_repo") or "")
    title = str(draft.get("title") or "").strip()
    body = str(draft.get("body") or "").strip()
    duplicate = str(check.get("duplicate_of") or "")
    if not target:
        return {"ok": False, "error": "No target repository; the leak check did not pass this draft."}
    leaks = find_leaks("\n".join([title, body]), removed,
                       allowed_repos=[cfg["engine_repo"], cfg["workflows_repo"]])
    if leaks:
        return {"ok": False, "error": f"Refused to file: the draft contains {', '.join(leaks)}."}
    text = body + footer(fp, str(cfg.get("conductor_version") or ""), int(sig.get("count") or 1))
    if duplicate:
        rc, out, err = gh(["issue", "comment", duplicate], text)
        url = out.splitlines()[-1] if rc == 0 and out else duplicate
    else:
        rc, out, err = gh(["issue", "create", "-R", target, "--title", title], text)
        url = out.splitlines()[-1] if rc == 0 and out else ""
    if rc != 0:
        return {"ok": False, "error": f"gh failed: {err or out}"}
    return {"ok": True, "issue_url": url, "commented": bool(duplicate)}


def main() -> None:
    cfg = read_stdin_json()
    action = str(cfg.get("action") or "")
    state_path = Path(str(cfg["state_file"]))
    fp = str(cfg["fingerprint"])
    folder = case_dir(state_path, fp)

    if action == "revise":
        emit({"ok": True, "case_id": str(cfg.get("case_id") or ""), "feedback": str(cfg.get("feedback") or ""),
              "summary": "Asking the analyst for a revised draft."})
    if action not in STATUS:
        emit({"ok": False, "error": f"Unknown action {action!r}.", "summary": f"Unknown action {action!r}."})

    with state_lock(state_path):
        sig = load_state(state_path)["signatures"].get(fp, {})
    result: dict = {"ok": True}
    if action == "file":
        removed_file = folder / "removed.json"
        removed = json.loads(removed_file.read_text(encoding="utf-8")) if removed_file.is_file() else {}
        result = file_issue(cfg, fp, sig, removed)

    status = STATUS[action] if result.get("ok") else "error"
    with state_lock(state_path):
        state = load_state(state_path)
        record = state["signatures"].setdefault(fp, {})
        record["status"] = status
        record["reason"] = str(cfg.get("reason") or result.get("error") or "")
        if cfg.get("verdict"):
            record["verdict"] = str(cfg["verdict"])
        if result.get("issue_url"):
            record["issue_url"] = result["issue_url"]
        state["history"].append({"at": to_iso(utc_now()), "fingerprint": fp, "outcome": status,
                                 "issue_url": result.get("issue_url", "")})
        save_state(state_path, state)
        remaining = len(state["queue"])

    if status != "error":
        # The original values are only needed while a draft can still change.
        (folder / "removed.json").unlink(missing_ok=True)
    if action == "dismiss":
        shutil.rmtree(folder, ignore_errors=True)

    if not result.get("ok"):
        summary = f"{fp}: {result.get('error')}"
    elif action == "file":
        summary = f"{'Commented on' if result.get('commented') else 'Filed'} {result.get('issue_url')} for {fp}."
    else:
        summary = f"{fp} {status}" + (f": {cfg.get('reason')}" if cfg.get("reason") else ".")
    emit({"ok": bool(result.get("ok")), "status": status, "issue_url": result.get("issue_url", ""),
          "queued": remaining, "error": result.get("error", ""), "summary": summary})


if __name__ == "__main__":
    main()

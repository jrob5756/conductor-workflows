#!/usr/bin/env python3
"""Spawn detached background pr-review workflows via `conductor run --web-bg`."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys

from state import load_state, save_state, state_lock

LAUNCH_TIMEOUT = 120

_DASHBOARD_RE = re.compile(r"Dashboard:\s*(https?://\S+)")
_PORT_RE = re.compile(r":(\d+)(?:/|\?|$)")
_RUN_ID_LOG_RE = re.compile(r"-([0-9a-fA-F]{6,16})\.bg\.(?:stderr|stdout)\.log\b")
_RUN_ID_TEXT_RE = re.compile(r"\brun[_\s-]?id[:=\s]+([0-9a-fA-F]{6,16})\b", re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_launch_output(text: str) -> dict[str, object]:
    """Extract dashboard_url, port, and run_id from `conductor run --web-bg` output."""
    url_match = _DASHBOARD_RE.search(text)
    dashboard_url = url_match.group(1).strip() if url_match else ""
    port: int | None = None
    if dashboard_url:
        port_match = _PORT_RE.search(dashboard_url)
        if port_match:
            port = int(port_match.group(1))
    run_id = ""
    log_match = _RUN_ID_LOG_RE.search(text)
    if log_match:
        run_id = log_match.group(1)
    else:
        id_match = _RUN_ID_TEXT_RE.search(text)
        if id_match:
            run_id = id_match.group(1)
    return {
        "dashboard_url": dashboard_url,
        "port": port,
        "run_id": run_id,
    }


def lookup_live_run(run_id: str, port: int | None) -> dict[str, object]:
    """Cross-check `conductor status --json --live` to confirm run_id and pid."""
    try:
        proc = subprocess.run(
            ["conductor", "status", "--json", "--live"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}
    for entry in payload.get("running") or []:
        if not isinstance(entry, dict):
            continue
        if run_id and str(entry.get("run_id") or "") == run_id:
            return entry
        if port is not None and entry.get("port") == port:
            return entry
    return {}


def build_command(
    *,
    pr_review_workflow: str,
    pr_number: int,
    merge: bool,
    ignored_checks: list[str],
) -> list[str]:
    return [
        "conductor",
        "run",
        pr_review_workflow,
        "--web-bg",
        "--input",
        f"pr={pr_number}",
        "--input",
        f"merge={'true' if merge else 'false'}",
        "--input",
        f"ignored_checks={json.dumps(ignored_checks)}",
    ]


def spawn_reviews(
    config: dict[str, object],
    *,
    runner=subprocess.run,
    status_lookup=lookup_live_run,
    now_fn=utc_now_iso,
) -> dict[str, object]:
    """Launch pr-review workflows for ready_prs and update persistent state."""
    ready_prs = config.get("ready_prs") or []
    repo_root = str(config.get("repo_root") or "")
    name_with_owner = str(config.get("name_with_owner") or "")
    pr_review_workflow = str(config.get("pr_review_workflow") or "pr-review")
    state_path = Path(str(config.get("state_file") or ""))
    merge = bool(config.get("merge", True))
    raw_ignored = config.get("ignored_checks")
    ignored_checks = [str(item) for item in raw_ignored] if isinstance(raw_ignored, list) else ["license/cla"]
    dry_run = bool(config.get("dry_run", False))
    max_polls = int(config.get("max_polls") or 0)
    session_polls = int(config.get("session_polls") or 0)
    debouncing_count = int(config.get("debouncing_count") or 0)

    spawned: list[dict[str, object]] = []
    failed: list[dict[str, object]] = []
    skipped: list[dict[str, object]] = []
    spawned_total = 0

    with state_lock(state_path):
        initial_state = load_state(state_path, name_with_owner)
        spawned_total = int(initial_state.get("spawned_total") or 0)

    for item in ready_prs:
        if not isinstance(item, dict):
            continue
        pr_number = int(item["number"])
        pr_key = str(pr_number)
        head_sha = str(item.get("head_sha") or "")
        activity_at = str(item.get("activity_at") or "")
        reason = str(item.get("reason") or "new_pr")
        triggers = item.get("triggers") or [reason]
        cmd = build_command(
            pr_review_workflow=pr_review_workflow,
            pr_number=pr_number,
            merge=merge,
            ignored_checks=ignored_checks,
        )

        if dry_run:
            spawned.append({
                "number": pr_number,
                "reason": reason,
                "triggers": triggers,
                "dry_run": True,
                "command": cmd,
                "run_id": "",
                "dashboard_url": "",
            })
            continue

        # Re-check state before launching so we never double-spawn a PR
        with state_lock(state_path):
            state = load_state(state_path, name_with_owner)
            prs_map = state["prs"]
            assert isinstance(prs_map, dict)
            entry = prs_map.get(pr_key)
            if isinstance(entry, dict) and isinstance(entry.get("active_run"), dict):
                skipped.append({
                    "number": pr_number,
                    "reason": "already_active",
                    "run_id": str(entry["active_run"].get("run_id") or ""),
                })
                continue

        try:
            proc = runner(
                cmd,
                cwd=repo_root or None,
                capture_output=True,
                text=True,
                timeout=LAUNCH_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failed.append({
                "number": pr_number,
                "reason": reason,
                "error": f"Failed to launch conductor run: {exc}",
            })
            continue

        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        if proc.returncode != 0:
            failed.append({
                "number": pr_number,
                "reason": reason,
                "error": combined or f"conductor run exited with status {proc.returncode}",
            })
            continue

        parsed = parse_launch_output(combined)
        run_id = str(parsed["run_id"] or "")
        port = parsed["port"] if isinstance(parsed["port"], int) else None
        dashboard_url = str(parsed["dashboard_url"] or "")
        live = status_lookup(run_id, port)
        pid = live.get("pid") if isinstance(live.get("pid"), int) else None
        if not run_id and live.get("run_id"):
            run_id = str(live["run_id"])
        spawned_at = now_fn()

        record = {
            "number": pr_number,
            "title": str(item.get("title") or ""),
            "url": str(item.get("url") or ""),
            "reason": reason,
            "triggers": triggers,
            "head_sha": head_sha,
            "activity_at": activity_at,
            "run_id": run_id,
            "pid": pid,
            "port": port,
            "dashboard_url": dashboard_url,
            "spawned_at": spawned_at,
            "dry_run": False,
        }

        with state_lock(state_path):
            state = load_state(state_path, name_with_owner)
            prs_map = state["prs"]
            assert isinstance(prs_map, dict)
            entry = dict(prs_map.get(pr_key) or {}) if isinstance(prs_map.get(pr_key), dict) else {}
            entry["active_run"] = {
                "run_id": run_id,
                "pid": pid,
                "port": port,
                "dashboard_url": dashboard_url,
                "spawned_at": spawned_at,
                "reason": reason,
                "target_sha": head_sha,
                "target_activity_at": activity_at,
            }
            entry["last_spawned_sha"] = head_sha
            entry["last_spawned_activity_at"] = activity_at or spawned_at
            entry["last_spawned_reason"] = reason
            entry["last_spawned_at"] = spawned_at
            entry["debounce_since"] = ""
            entry["was_draft"] = False
            prs_map[pr_key] = entry
            state["spawned_total"] = int(state.get("spawned_total") or 0) + 1
            spawned_total = int(state["spawned_total"])
            history = state.get("spawn_history")
            if isinstance(history, list):
                history.append(record)
            save_state(state_path, state)

        spawned.append(record)

    should_stop = max_polls > 0 and session_polls >= max_polls
    prefix = "[dry-run] Would spawn" if dry_run else "Spawned"
    parts = [f"{prefix} {len(spawned)} pr-review run(s)"]
    if spawned:
        listed = ", ".join(
            f"#{s['number']}" + (f" ({s['run_id']})" if s.get("run_id") else "")
            for s in spawned[:5]
        )
        parts[0] += f": {listed}"
    if failed:
        parts.append(f"{len(failed)} launch failure(s)")
    if debouncing_count:
        parts.append(f"{debouncing_count} debouncing")
    summary = "; ".join(parts)

    return {
        "ok": len(failed) == 0,
        "spawned": spawned,
        "failed": failed,
        "skipped": skipped,
        "spawned_total": spawned_total,
        "should_stop": should_stop,
        "summary": summary,
        "wait_reason": summary,
    }


def main() -> None:
    raw = sys.stdin.read().strip()
    config = json.loads(raw) if raw else {}
    result = spawn_reviews(config)
    print(json.dumps(result))


if __name__ == "__main__":
    main()

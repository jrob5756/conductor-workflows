#!/usr/bin/env python3
"""Apply the gate's decisions and start research runs within the caps.

Skipped threads get a one-line card you can overrule with 👍. Threads to
research (including ones you asked for) each get a card and a detached
`inbox-answer` run (`conductor run ... --web-bg`), up to
`max_concurrent_research` at once and `max_research_per_hour`. Anything over
the caps waits in the queue with a card saying why.
"""

from __future__ import annotations

from datetime import timedelta
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from cards import render_closed, render_queued, render_researching, render_skipped
from common import (
    emit,
    load_state,
    one_line,
    read_stdin_json,
    record_history,
    requests_dir,
    save_state,
    seconds_since,
    state_lock,
    thread_slug,
    to_iso,
    utc_now,
    write_private,
)
from poll import M365, show_card

LAUNCH_TIMEOUT = 120
MAX_GATE_ATTEMPTS = 2

_DASHBOARD_RE = re.compile(r"Dashboard:\s*(https?://\S+)")
_RUN_ID_LOG_RE = re.compile(r"-([0-9a-fA-F]{6,16})\.bg\.(?:stderr|stdout)\.log\b")
_RUN_ID_TEXT_RE = re.compile(r"\brun[_\s-]?id[:=\s]+([0-9a-fA-F]{6,16})\b", re.IGNORECASE)


def parse_launch_output(text: str) -> dict[str, str]:
    url = _DASHBOARD_RE.search(text)
    run = _RUN_ID_LOG_RE.search(text) or _RUN_ID_TEXT_RE.search(text)
    return {"dashboard_url": url.group(1).strip() if url else "", "run_id": run.group(1) if run else ""}


def apply_decisions(state: dict, gate_batch: list[dict], decisions: list, now) -> tuple[list[dict], list[dict]]:
    """Return (threads to skip, threads now queued for research)."""
    by_key = {str(d.get("key")): d for d in decisions or [] if isinstance(d, dict)}
    skipped, queued = [], []
    for item in gate_batch or []:
        thread = state["threads"].get(str(item.get("key")))
        if not thread or thread.get("status") != "gating":
            continue
        decision = by_key.get(thread["key"])
        if decision is None:
            thread["gate_attempts"] = int(thread.get("gate_attempts") or 0) + 1
            if thread["gate_attempts"] < MAX_GATE_ATTEMPTS:
                thread["status"] = "pending"
                continue
            decision = {"verdict": "skip", "reason": "the gate gave no decision twice"}
        thread["gate_attempts"] = 0
        thread["gate_reason"] = one_line(str(decision.get("reason") or ""), 200)
        if decision.get("question"):
            thread["summary"] = one_line(str(decision["question"]), 200)
        if str(decision.get("verdict") or "").lower() == "research":
            thread["status"] = "queued"
            thread["queued_reason"] = ""
            queued.append(thread)
        else:
            thread["status"] = "skipped"
            state["totals"]["skipped"] = int(state["totals"].get("skipped") or 0) + 1
            skipped.append(thread)
        record_history(state, f"gate_{thread['status']}", thread["key"], reason=thread["gate_reason"])
    return skipped, queued


def research_slots(state: dict, cfg: dict, now) -> tuple[int, str]:
    """How many runs may start now, and why not when zero."""
    starts = [s for s in state["research_starts"] if (seconds_since(s, now) or 1e9) < 3600]
    state["research_starts"] = starts
    running = sum(1 for t in state["threads"].values() if t.get("status") == "researching")
    limits = []
    concurrent = int(cfg.get("max_concurrent_research") or 0)
    per_hour = int(cfg.get("max_research_per_hour") or 0)
    if concurrent:
        limits.append((concurrent - running, f"waiting for a research slot ({running}/{concurrent} running)"))
    if per_hour:
        limits.append((per_hour - len(starts), f"hourly limit reached ({len(starts)}/{per_hour})"))
    if not limits:
        return 1_000_000, ""
    slots, why = min(limits, key=lambda pair: pair[0])
    return max(0, slots), why


def launch_env(cfg: dict) -> dict[str, str]:
    env = dict(os.environ)
    if cfg.get("ado_organization"):
        env["INBOX_ADO_ORG"] = str(cfg["ado_organization"])
    if not env.get("GITHUB_TOKEN") and shutil.which("gh"):
        try:
            proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=15)
            if proc.returncode == 0 and proc.stdout.strip():
                env["GITHUB_TOKEN"] = proc.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return env


def build_command(cfg: dict, request_file: Path, card_id: str) -> list[str]:
    return [
        "conductor", "run", str(cfg["answer_workflow"]), "--web-bg",
        "--input", f"request_file={request_file}",
        "--input", f"state_file={cfg['state_file']}",
        "--input", f"card_id={card_id}",
        "--input", f"research_model={cfg.get('research_model') or ''}",
        "--input", f"repos_dir={cfg.get('repos_dir') or ''}",
        "--input", f"cooldown_seconds={int(cfg.get('cooldown_seconds') or 0)}",
    ]


def start_research(state: dict, cfg: dict, thread: dict, m365: M365, now, *, runner=subprocess.run) -> str:
    """Post the card, write the request and launch inbox-answer. Returns an error or ""."""
    path = requests_dir(Path(cfg["state_file"])) / f"{thread_slug(thread['key'])}.json"
    write_private(path, json.dumps({"thread": thread, "me": cfg["me"], "created_at": to_iso(now)}, indent=2))
    card_id = show_card(m365, state, thread, render_researching(thread, now))
    cwd = Path(os.path.expanduser(str(cfg.get("repos_dir") or "~")))
    try:
        proc = runner(build_command(cfg, path, card_id), capture_output=True, text=True,
                      timeout=LAUNCH_TIMEOUT, cwd=str(cwd if cwd.is_dir() else Path.home()), env=launch_env(cfg))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not launch inbox-answer: {exc}"
    output = f"{proc.stdout}\n{proc.stderr}"
    if proc.returncode != 0:
        return f"inbox-answer exited {proc.returncode}: {one_line(proc.stderr or proc.stdout, 300)}"
    launched = parse_launch_output(output)
    thread.update(status="researching", research_started_at=to_iso(now), run_id=launched["run_id"],
                  dashboard_url=launched["dashboard_url"], queued_reason="", superseded=False,
                  context_changed=False)
    state["research_starts"].append(to_iso(now))
    state["totals"]["researched"] = int(state["totals"].get("researched") or 0) + 1
    if launched["dashboard_url"]:
        m365.update_card(card_id, render_researching(thread, now, launched["dashboard_url"]))
    record_history(state, "research_started", thread["key"], run_id=launched["run_id"])
    return ""


def main() -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg.get("state_file") or ""))
    dry_run = bool(cfg.get("dry_run"))
    now = utc_now()
    m365 = M365()
    lines: list[str] = []
    try:
        with state_lock(state_path):
            state = load_state(state_path)
            skipped, queued = apply_decisions(state, cfg.get("gate_batch") or [], cfg.get("decisions") or [], now)
            usage = cfg.get("gate_tokens")
            if isinstance(usage, (int, float)) and usage > 0:
                state["totals"]["gate_tokens"] = int(state["totals"].get("gate_tokens") or 0) + int(usage)
            if dry_run:
                lines += [f"would skip {t.get('sender')}: {t.get('gate_reason')}" for t in skipped]
                lines += [f"would research {t.get('sender')}: {t.get('summary') or t.get('preview')}" for t in queued]
                emit({"ok": True, "should_stop": True, "started": 0, "skipped": len(skipped),
                      "summary": "[dry-run] " + ("; ".join(lines) or "nothing to research")})

            for thread in skipped:
                try:
                    show_card(m365, state, thread, render_skipped(thread, thread.get("gate_reason") or "", now))
                except Exception as exc:  # noqa: BLE001 - the thread stays skipped without a card
                    lines.append(f"card failed for {thread['key']}: {exc}")

            waiting = sorted((t for t in state["threads"].values() if t.get("status") in ("requested", "queued")),
                             key=lambda t: (t.get("status") != "requested", str(t.get("last_other_at") or "")))
            started = 0
            for thread in waiting:
                slots, why = research_slots(state, cfg, now)
                if slots <= 0:
                    if thread.get("queued_reason") != why or not thread.get("card_id"):
                        thread["status"], thread["queued_reason"] = "queued", why
                        try:
                            show_card(m365, state, thread, render_queued(thread, why, now))
                        except Exception:  # noqa: BLE001
                            pass
                    continue
                error = start_research(state, cfg, thread, m365, now)
                if error:
                    thread["status"] = "failed"
                    lines.append(error)
                    record_history(state, "research_launch_failed", thread["key"], error=error)
                    try:
                        show_card(m365, state, thread, render_closed(thread, "failed", now, error))
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    started += 1
            save_state(state_path, state)
        polls, max_polls = int(cfg.get("session_polls") or 0), int(cfg.get("max_polls") or 0)
        summary = f"Gate: {len(queued)} to research, {len(skipped)} skipped; started {started} research run(s)."
        if lines:
            summary += " " + "; ".join(lines)
        emit({"ok": True, "should_stop": bool(max_polls) and polls >= max_polls, "started": started,
              "skipped": len(skipped), "summary": summary})
    finally:
        m365.close()


if __name__ == "__main__":
    main()

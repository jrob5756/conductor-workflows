#!/usr/bin/env python3
"""Deliver an inbox-answer result: re-check the thread, then update the card (and Outlook).

Before anything is shown, the thread is read again. If you replied while the
research ran, the card just says so. Otherwise:

- Teams: the card carries the draft, its sources and an "Open reply" link
  that opens the chat with the draft in the compose box. Nothing is sent.
- Mail: a reply-all draft is saved in the Outlook conversation
  (`sendImmediately` is always false) and the card links to the email.

Model, tokens and time on the card come from this run's Conductor event log.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from datetime import timedelta

from cards import render_closed, render_draft, render_no_answer
from common import (
    emit,
    load_state,
    read_stdin_json,
    record_history,
    save_state,
    state_lock,
    to_iso,
    utc_now,
)
from poll import M365, new_thread, sender_of, show_card

RESEARCH_AGENT = "researcher"


def event_logs() -> list[Path]:
    return sorted((Path(tempfile.gettempdir()) / "conductor").glob("conductor-inbox-answer-*.events.jsonl"),
                  key=lambda p: p.stat().st_mtime, reverse=True)


def find_event_log(run_id: str, request_file: str) -> Path | None:
    """This run's event log: by CONDUCTOR_RUN_ID, else the newest log started with our request file."""
    logs = event_logs()
    if run_id:
        for path in logs:
            if path.name.endswith(f"-{run_id}.events.jsonl"):
                return path
    for path in logs[:20]:
        try:
            with path.open(encoding="utf-8") as handle:
                first = json.loads(handle.readline() or "{}")
        except (OSError, json.JSONDecodeError):
            continue
        inputs = (first.get("data") or {}).get("inputs") or {}
        if request_file and inputs.get("request_file") == request_file:
            return path
    return None


def run_usage(log: Path | None, agent: str = RESEARCH_AGENT) -> dict:
    """Tokens across the run, plus the research agent's model and time."""
    usage = {"model": "", "tokens": 0, "elapsed": 0.0}
    if log is None:
        return usage
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except OSError:
        return usage
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "agent_completed":
            continue
        data = event.get("data") or {}
        usage["tokens"] += int(data.get("tokens") or 0)
        if data.get("agent_name") == agent:
            usage["model"] = str(data.get("model") or usage["model"])
            usage["elapsed"] += float(data.get("elapsed") or 0)
    return usage


def replied_since(m365: M365, thread: dict, me: dict) -> bool:
    """Did you answer the thread after the message being researched?"""
    since = str(thread.get("trigger_at") or "")
    if thread.get("source") == "chat" and thread.get("chat_id"):
        for message in m365.chat_messages(str(thread["chat_id"]), top=10):
            if sender_of(message).get("id") == me.get("id") and str(message.get("createdDateTime") or "") > since:
                return True
    elif thread.get("source") == "mail" and thread.get("conversation_id") and me.get("upn"):
        upn = str(me["upn"]).replace("'", "''")
        for message in m365.mail_query(f"?$filter=from/emailAddress/address eq '{upn}' and receivedDateTime ge {since}"
                                       "&$top=25&$select=conversationId,isDraft"):
            if message.get("conversationId") == thread["conversation_id"] and not message.get("isDraft"):
                return True
    return False


def save_mail_draft(m365: M365, thread: dict, draft: str) -> str:
    """Create a reply-all draft in the conversation. Returns an error or ""."""
    message_id = str((thread.get("reply") or {}).get("message_id") or "")
    if not message_id:
        return "no message to reply to"
    try:
        m365.call("mail", "ReplyAllToMessage", {"id": message_id, "comment": draft, "sendImmediately": False})
    except Exception as exc:  # noqa: BLE001 - the card still carries the draft text
        return f"could not save the Outlook draft: {exc}"
    return ""


def main() -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg.get("state_file") or "")) if cfg.get("state_file") else None
    prepared = cfg.get("prepared") or {}
    thread, me = dict(prepared.get("thread") or {}), dict(prepared.get("me") or {})
    result = cfg.get("result") or {}
    card_id = str(cfg.get("card_id") or prepared.get("card_id") or "")
    request_file = str(cfg.get("request_file") or "")
    if not thread.get("key") and request_file and Path(request_file).is_file():
        try:
            request = json.loads(Path(request_file).read_text(encoding="utf-8"))
            thread, me = dict(request.get("thread") or {}), dict(request.get("me") or {})
        except (OSError, json.JSONDecodeError):
            pass
    if not thread.get("key"):
        state_path = None  # nothing to track; the card (if any) is still updated
    cooldown = int(cfg.get("cooldown_seconds") or 0)
    now = utc_now()
    usage = run_usage(find_event_log(os.environ.get("CONDUCTOR_RUN_ID", ""), request_file))
    run_id = os.environ.get("CONDUCTOR_RUN_ID", "")
    m365 = M365()
    try:
        state = load_state(state_path) if state_path else None
        tracked = state["threads"].get(thread.get("key")) if state else None
        if cfg.get("failure"):
            status = "failed"
        elif tracked and tracked.get("muted"):
            status = "muted"
        elif (tracked and tracked.get("superseded")) or replied_since(m365, thread, me):
            status = "dropped"
        elif not result.get("answerable") or not str(result.get("draft") or "").strip():
            status = "no_answer"
        else:
            status = "drafted"

        note = ""
        if status == "drafted" and thread.get("source") == "mail":
            note = save_mail_draft(m365, thread, str(result["draft"]).strip())
        if status == "drafted":
            content = render_draft(thread, result, usage, now, run_id=run_id)
            if note:
                content += f"<p><i>{note}</i></p>"
        elif status == "no_answer":
            content = render_no_answer(thread, result, usage, now, run_id=run_id)
        elif status == "failed":
            content = render_closed(thread, "failed", now, str(cfg.get("failure")))
        else:
            content = render_closed(thread, status, now)

        if state_path:
            with state_lock(state_path):
                state = load_state(state_path)
                record = state["threads"].setdefault(thread["key"], new_thread(thread["key"], {}))
                for field, value in thread.items():
                    record.setdefault(field, value)
                record["card_id"] = card_id or record.get("card_id", "")
                card_id = show_card(m365, state, record, content)
                record.update(status=status, delivered_at=to_iso(now), confidence=result.get("confidence", ""),
                              usage=usage, superseded=False)
                if status in ("drafted", "no_answer") and cooldown:
                    record["cooldown_until"] = to_iso(now + timedelta(seconds=cooldown))
                totals = state["totals"]
                totals["research_tokens"] = int(totals.get("research_tokens") or 0) + int(usage["tokens"])
                if status == "drafted":
                    totals["drafted"] = int(totals.get("drafted") or 0) + 1
                record_history(state, f"delivered_{status}", thread["key"], tokens=usage["tokens"])
                save_state(state_path, state)
        else:
            card_id = show_card(m365, {"cards": {}}, {"key": thread.get("key", ""), "card_id": card_id}, content)

        if request_file:
            Path(request_file).unlink(missing_ok=True)
        summary = {
            "drafted": "Draft ready" + (" and saved in Outlook" if thread.get("source") == "mail" and not note else ""),
            "no_answer": "No solid answer found",
            "dropped": "Dropped: you replied while research ran",
            "muted": "Thread was muted; nothing delivered",
            "failed": f"Research failed: {cfg.get('failure')}",
        }[status]
        emit({"ok": True, "status": status, "card_id": card_id, "tokens": usage["tokens"],
              "model": usage["model"], "summary": f"{summary}{' (' + note + ')' if note else ''}."})
    except Exception as exc:  # noqa: BLE001 - surfaced as the run's failure
        emit({"ok": False, "status": "failed", "card_id": card_id, "tokens": usage["tokens"],
              "model": usage["model"], "summary": f"Delivery failed: {type(exc).__name__}: {exc}"})
    finally:
        m365.close()


if __name__ == "__main__":
    main()

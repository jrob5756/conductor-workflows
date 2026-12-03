#!/usr/bin/env python3
"""Build the research request for inbox-answer.

Three ways in:
- `request_file`: written by inbox-monitor's dispatch step (the usual path);
- `chat_id`: answer the latest unanswered message(s) in a Teams chat;
- `mail_id`: answer one Outlook message.

The thread is re-read here so the researcher sees fuller context than the
gate did: up to 20 chat messages, or the whole email body.
"""

from __future__ import annotations

import json
from pathlib import Path

from bootstrap import resolve_identity
from cache import TeamsCache, find_script
from common import clip, emit, html_to_text, one_line, read_stdin_json, to_iso, utc_now
from mcp_client import McpError
from poll import M365, chat_kind, chat_link, message_text, sender_of, split_after_mine, transcript

FULL_CONTEXT_LIMIT = 4000


def unwrap_message(found: object) -> dict:
    if isinstance(found, dict) and isinstance(found.get("message"), dict):
        return found["message"]
    return found if isinstance(found, dict) else {}


def mail_thread(m365: M365, message_id: str) -> dict:
    message = unwrap_message(m365.call("mail", "GetMessage", {"id": message_id}))
    if not message.get("id"):
        raise McpError(f"Message {message_id} was not found.")
    sender = (message.get("from") or {}).get("emailAddress") or {}
    body = message.get("body") if isinstance(message.get("body"), dict) else {}
    text = html_to_text(body.get("content")) if str(body.get("contentType") or "").lower() == "html" \
        else str(body.get("content") or message.get("bodyPreview") or "")
    name = str(sender.get("name") or sender.get("address") or "Someone")
    return {
        "key": f"mail:{message.get('conversationId') or message_id}", "source": "mail", "kind": "mail",
        "conversation_id": str(message.get("conversationId") or ""), "label": name, "sender": name,
        "sender_upn": str(sender.get("address") or ""), "subject": str(message.get("subject") or ""),
        "trigger_id": message_id, "trigger_at": str(message.get("receivedDateTime") or ""),
        "question": clip(text, FULL_CONTEXT_LIMIT), "preview": one_line(text, 200), "context": "",
        "reply": {"type": "mail", "message_id": message_id}, "web_link": str(message.get("webLink") or ""),
    }


def chat_thread(m365: M365, chat_id: str, me: dict, base: dict | None = None) -> dict:
    messages = m365.chat_messages(chat_id, top=20)
    _, before, after = split_after_mine(messages, me["id"])
    if not after:
        others = [m for m in sorted(messages, key=lambda m: str(m.get("createdDateTime") or ""))
                  if sender_of(m).get("id") and sender_of(m).get("id") != me["id"] and message_text(m)]
        after, before = others[-1:], [m for m in messages if m not in others[-1:]][-10:]
    if not after:
        raise McpError("That chat has no message from someone else to answer.")
    thread = dict(base or {})
    name = str(sender_of(after[-1]).get("displayName") or "Someone")
    trigger = str(thread.get("trigger_id") or "")
    if thread.get("kind") == "mention" and trigger:
        # Keep the gate's view of a mention; just widen the context around it.
        focus = [m for m in after if str(m.get("id")) == trigger] or after
    else:
        focus = after
    thread.update({
        "key": thread.get("key") or f"chat:{chat_id}", "source": "chat",
        "kind": thread.get("kind") or ("direct" if chat_kind(chat_id) == "oneOnOne" else "mention"),
        "chat_id": chat_id, "label": thread.get("label") or name, "sender": thread.get("sender") or name,
        "trigger_id": trigger or str(after[-1].get("id") or ""),
        "trigger_at": thread.get("trigger_at") or str(after[-1].get("createdDateTime") or ""),
        "question": clip("\n".join(message_text(m) for m in focus), FULL_CONTEXT_LIMIT),
        "context": transcript(before[-12:] + [m for m in after if m not in focus], me["id"], limit=FULL_CONTEXT_LIMIT),
        "reply": {"type": "teams_chat", "chat_id": chat_id},
        "web_link": thread.get("web_link") or chat_link(chat_id),
    })
    thread["preview"] = one_line(thread["question"], 200)
    return thread


def main() -> None:
    cfg = read_stdin_json()
    m365 = M365()
    try:
        request_file = str(cfg.get("request_file") or "").strip()
        if request_file:
            request = json.loads(Path(request_file).read_text(encoding="utf-8"))
            thread, me = dict(request["thread"]), dict(request["me"])
            if thread.get("source") == "mail":
                thread.update({k: v for k, v in mail_thread(m365, thread["reply"]["message_id"]).items()
                               if k in ("question", "preview", "subject", "web_link")})
            elif thread.get("source") == "chat":
                thread = chat_thread(m365, thread["chat_id"], me, thread)
        else:
            me = resolve_identity(TeamsCache(find_script("")))
            if cfg.get("chat_id"):
                thread = chat_thread(m365, str(cfg["chat_id"]).strip(), me)
            elif cfg.get("mail_id"):
                thread = mail_thread(m365, str(cfg["mail_id"]).strip())
            else:
                raise ValueError("Give request_file, chat_id or mail_id.")
        where = {
            "direct": f"a Teams 1:1 chat with {thread.get('sender')}",
            "mention": f"an @mention in {thread.get('label') or 'Teams'}",
            "mail": f"an email from {thread.get('sender')} (subject: {thread.get('subject') or '(none)'})",
        }.get(str(thread.get("kind")), "Teams")
        emit({"ok": True, "error": "", "thread": thread, "me": me, "where": where,
              "question": thread.get("question") or "", "context": thread.get("context") or "",
              "card_id": str(cfg.get("card_id") or thread.get("card_id") or ""),
              "prepared_at": to_iso(utc_now())})
    except Exception as exc:  # noqa: BLE001 - reported and routed to the failure terminal
        emit({"ok": False, "error": f"{type(exc).__name__}: {exc}", "thread": {}, "me": {}, "where": "",
              "question": "", "context": "", "card_id": str(cfg.get("card_id") or "")})
    finally:
        m365.close()


if __name__ == "__main__":
    main()

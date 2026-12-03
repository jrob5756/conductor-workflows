#!/usr/bin/env python3
"""One inbox-monitor cycle: wait out the interval, read Teams and Outlook, apply the rules.

Token-free. Each cycle:

1. reads your reactions on the self-chat cards (👍 research / good, 👎 bad, 🔇 mute);
2. lists chats once (newest first) and fetches messages only for 1:1 chats
   with something new from someone else;
3. finds @mentions in group chats and channels with one search;
4. reads new Focused mail addressed to you (To:, internal senders by default);
5. closes threads you replied to or read, and edits or removes their cards;
6. hands threads that have been quiet for `settle` to the gate.

State lives in one JSON file shared with the inbox-answer runs; message
text stays on this machine (file mode 0600).
"""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import parse_qs, quote, unquote, urlparse

from cache import TeamsCache, channel_team_map
from cards import render_closed
from common import (
    MAX_CONSECUTIVE_ERRORS,
    MAX_HANDLED_IDS,
    SELF_CHAT_ID,
    clip,
    emit,
    html_to_text,
    load_state,
    one_line,
    parse_iso,
    read_stdin_json,
    record_history,
    save_state,
    seconds_since,
    state_lock,
    to_iso,
    utc_now,
)
from mcp_client import AuthError, McpSession

LOOKBACK_FIRST_RUN = timedelta(hours=24)
MAIL_OVERLAP = timedelta(minutes=5)
MAIL_MAX_LOOKBACK = timedelta(days=3)
MENTION_LOOKBACK_DAYS = 2
MAX_GATE_BATCH = 12
STALE_RESEARCH_SECONDS = 45 * 60
MAX_SEEN_IDS = 400

# Thread statuses
ACTIVE = {"pending", "requested", "queued", "researching"}
CARD_OPEN = {"skipped", "queued", "researching", "drafted", "no_answer", "failed"}
CLOSED = {"idle", "replied", "dropped", "read", "muted"}

_AUTOMATED_SENDER = re.compile(r"(no-?reply|do-?not-?reply|notifications?|mailer-daemon|postmaster|alerts?)@", re.I)


# ---------------------------------------------------------------------------
# Microsoft 365 access (one lazily opened session per server)
# ---------------------------------------------------------------------------

class M365:
    def __init__(self) -> None:
        self._sessions: dict[str, McpSession] = {}

    def _session(self, server: str) -> McpSession:
        if server not in self._sessions:
            self._sessions[server] = McpSession(server).__enter__()
        return self._sessions[server]

    def close(self) -> None:
        for session in self._sessions.values():
            session.__exit__(None, None, None)
        self._sessions.clear()

    def call(self, server: str, tool: str, args: dict) -> object:
        return self._session(server).call(tool, args)

    def list_chats(self) -> list[dict]:
        found = self.call("teams", "ListChats", {})
        return [c for c in (found.get("chats") if isinstance(found, dict) else None) or [] if isinstance(c, dict)]

    def chat_messages(self, chat_id: str, top: int = 15, include: str = "") -> list[dict]:
        args: dict = {"chatId": chat_id, "top": top}
        if include:
            args["include"] = include
        found = self.call("teams", "ListChatMessages", args)
        return [m for m in (found.get("messages") if isinstance(found, dict) else None) or [] if isinstance(m, dict)]

    def mention_hits(self, since_date: str) -> list[dict]:
        found = self.call("teams", "SearchTeamMessagesQueryParameters",
                          {"queryString": f"IsMentioned:true sent>={since_date}", "size": 25})
        hits: list[dict] = []
        for block in (found.get("value") if isinstance(found, dict) else None) or []:
            for container in block.get("hitsContainers") or []:
                hits += [h for h in container.get("hits") or [] if isinstance(h, dict)]
        return hits

    def channel_replies(self, team_id: str, channel_id: str, message_id: str) -> list[dict]:
        found = self.call("teams", "ListChannelMessageReplies",
                          {"teamId": team_id, "channelId": channel_id, "messageId": message_id, "top": 20})
        return [m for m in (found.get("messages") or found.get("replies") or []) if isinstance(m, dict)] \
            if isinstance(found, dict) else []

    def mail_query(self, query: str, *, max_pages: int = 8) -> list[dict]:
        """Run an OData message query, following nextLink (the server caps each page at ~50 KB)."""
        found = self.call("mail", "SearchMessagesQueryParameters", {"queryParameters": query})
        messages: list[dict] = []
        for _ in range(max_pages):
            if not isinstance(found, dict):
                break
            messages += [m for m in found.get("value") or [] if isinstance(m, dict)]
            next_link = found.get("@odata.nextLink") or found.get("nextLink")
            if not next_link:
                break
            found = self.call("mail", "SearchMessagesQueryParameters", {"nextLink": next_link})
        return messages

    def post_card(self, content: str) -> str:
        found = self.call("teams", "SendMessageToSelf", {"content": content, "contentType": "html"})
        card_id = str(found.get("id") or "") if isinstance(found, dict) else ""
        if not card_id:
            raise RuntimeError("SendMessageToSelf returned no message id.")
        return card_id

    def update_card(self, card_id: str, content: str) -> None:
        self.call("teams", "UpdateChatMessage",
                  {"chatId": SELF_CHAT_ID, "messageId": card_id, "content": content, "contentType": "html"})

    def delete_card(self, card_id: str) -> None:
        self.call("teams", "DeleteChatMessage", {"chatId": SELF_CHAT_ID, "messageId": card_id})


def show_card(m365: "M365", state: dict, thread: dict, content: str) -> str:
    """Edit the thread's card in place, or post a new one (also when the old one was deleted)."""
    card_id = str(thread.get("card_id") or "")
    if card_id:
        try:
            m365.update_card(card_id, content)
            return card_id
        except AuthError:
            raise
        except Exception:  # noqa: BLE001 - deleted by you; post a fresh card instead
            state["cards"].pop(card_id, None)
    card_id = m365.post_card(content)
    thread["card_id"] = card_id
    state["cards"][card_id] = thread["key"]
    return card_id


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def chat_kind(chat_id: str) -> str:
    if chat_id.startswith("48:"):
        return "self"
    if "@unq.gbl.spaces" in chat_id:
        return "oneOnOne"
    if chat_id.startswith("19:meeting_"):
        return "meeting"
    return "group"


def sender_of(message: dict) -> dict:
    sender = message.get("from")
    if isinstance(sender, dict) and isinstance(sender.get("user"), dict):
        sender = sender["user"]
    return sender if isinstance(sender, dict) else {}


def is_human(message: dict) -> bool:
    sender = sender_of(message)
    body = message.get("body") if isinstance(message.get("body"), dict) else {}
    return bool(sender.get("id")) and bool(html_to_text(body.get("content"))) \
        and str(message.get("messageType") or "message") == "message"


def message_text(message: dict) -> str:
    body = message.get("body") if isinstance(message.get("body"), dict) else {}
    return html_to_text(body.get("content"))


def transcript(messages: list[dict], me_id: str, limit: int = 1500) -> str:
    lines = []
    for message in messages:
        sender = sender_of(message)
        name = "Me" if sender.get("id") == me_id else (sender.get("displayName") or "Someone")
        lines.append(f"{name}: {one_line(message_text(message), 400)}")
    text = "\n".join(lines)
    return text if len(text) <= limit else "…" + text[-limit:]


def split_after_mine(messages: list[dict], me_id: str) -> tuple[str, list[dict], list[dict]]:
    """Oldest-first human messages -> (time of my last message, earlier context, others' messages after it)."""
    ordered = sorted((m for m in messages if is_human(m)), key=lambda m: str(m.get("createdDateTime") or ""))
    last_mine = ""
    for message in ordered:
        if sender_of(message).get("id") == me_id:
            last_mine = str(message.get("createdDateTime") or "")
    after = [m for m in ordered if sender_of(m).get("id") != me_id and str(m.get("createdDateTime") or "") > last_mine]
    before = [m for m in ordered if m not in after]
    return last_mine, before[-8:], after[-6:]


def reaction_kind(reaction_type: str) -> str:
    value = str(reaction_type or "").strip().lower()
    if value.startswith("👍") or value in {"like", "thumbsup", "yes"}:
        return "up"
    if value.startswith("👎") or value in {"dislike", "thumbsdown", "no"}:
        return "down"
    if value.startswith("🔇") or value.startswith("🔕") or value in {"mute", "muted"}:
        return "mute"
    return ""


def parent_message_id(web_link: str) -> str:
    """Channel reply links carry the thread root as parentMessageId (sometimes inside `context`)."""
    if not web_link:
        return ""
    query = parse_qs(urlparse(web_link).query)
    if query.get("parentMessageId"):
        return query["parentMessageId"][0]
    for context in query.get("context") or []:
        try:
            data = json.loads(unquote(context))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("parentMessageId"):
            return str(data["parentMessageId"])
    return ""


def chat_link(chat_id: str) -> str:
    return f"https://teams.microsoft.com/l/chat/{quote(chat_id, safe='')}/conversations"


def addresses(recipients: object) -> set[str]:
    found = set()
    for item in recipients or []:
        if isinstance(item, dict):
            address = (item.get("emailAddress") or {}).get("address")
            if address:
                found.add(str(address).lower())
    return found


def remember(seen: list, value: str) -> None:
    if value and value not in seen:
        seen.append(value)
        del seen[:-MAX_SEEN_IDS]


# ---------------------------------------------------------------------------
# Thread bookkeeping
# ---------------------------------------------------------------------------

def new_thread(key: str, base: dict) -> dict:
    return {
        "key": key, "status": "idle", "card_id": "", "muted": False, "no_followups": False,
        "cooldown_until": "", "handled_ids": [], "feedback": [], "run_id": "", "dashboard_url": "",
        "research_started_at": "", "superseded": False, **base,
    }


class Changes:
    """Card edits and deletions to apply once scanning is done."""

    def __init__(self) -> None:
        self.updates: dict[str, str] = {}
        self.deletes: set[str] = set()

    def update(self, card_id: str, content: str) -> None:
        if card_id:
            self.updates[card_id] = content

    def delete(self, card_id: str) -> None:
        if card_id:
            self.deletes.add(card_id)
            self.updates.pop(card_id, None)


def close_thread(state: dict, thread: dict, how: str, changes: Changes, now, *, cooldown_seconds: int = 0) -> None:
    """Close a thread because you replied ("replied") or read it ("read")."""
    status, card = thread.get("status"), thread.get("card_id")
    if status == "researching":
        thread["superseded"] = True
        return
    if status in ("pending", "requested") and not card:
        thread["status"] = how
    elif status == "skipped":
        changes.delete(card)
        state["cards"].pop(card, None)
        thread.update(status=how, card_id="")
    elif status in ("queued", "requested"):
        changes.update(card, render_closed(thread, "dropped" if how == "replied" else "read", now))
        thread["status"] = how
    elif status in ("drafted", "no_answer", "failed") and how == "replied":
        changes.update(card, render_closed(thread, "replied", now))
        thread["status"] = "replied"
    else:
        return
    if how == "replied" and cooldown_seconds and status in ("drafted", "no_answer"):
        thread["cooldown_until"] = to_iso(now + timedelta(seconds=cooldown_seconds))
    record_history(state, f"closed_{how}", thread["key"], previous=status)


def record_trigger(state: dict, key: str, base: dict, trigger: dict, now) -> dict | None:
    """Fold a new message from someone else into its thread. Returns the thread when it is (re)opened."""
    thread = state["threads"].setdefault(key, new_thread(key, base))
    thread.update({k: v for k, v in base.items() if v not in (None, "")})
    trigger_id = str(trigger.get("id") or "")
    if trigger_id and trigger_id in thread["handled_ids"]:
        return None
    if trigger_id:
        thread["handled_ids"] = (thread["handled_ids"] + [trigger_id])[-MAX_HANDLED_IDS:]
    if thread.get("muted"):
        return None
    status = thread.get("status", "idle")
    cooling = (seconds_since(thread.get("cooldown_until"), now) or 0) < 0
    if status in ("drafted", "no_answer") and (thread.get("no_followups") or cooling):
        return None
    if status in CLOSED and cooling:
        return None
    for field in ("question", "context", "trigger_at", "unread", "preview", "subject", "reply", "web_link"):
        if field in trigger:
            thread[field] = trigger[field]
    thread["trigger_id"] = trigger_id
    thread["last_other_at"] = max(str(thread.get("last_other_at") or ""), str(trigger.get("trigger_at") or ""))
    if status == "researching":
        thread["context_changed"] = True
        return thread
    if status in ("queued", "requested"):
        return thread
    if status in CLOSED and thread.get("card_id") and status != "muted":
        thread["card_id"] = ""
    thread["status"] = "pending"
    thread["superseded"] = False
    record_history(state, "trigger", key, previous=status)
    return thread


# ---------------------------------------------------------------------------
# Scanners
# ---------------------------------------------------------------------------

def apply_reactions(state: dict, me: dict, card_messages: list[dict], changes: Changes, now) -> list[str]:
    """Apply your new reactions on cards. Returns short descriptions of what changed."""
    notes: list[str] = []
    for message in card_messages:
        card_id = str(message.get("id") or "")
        key = state["cards"].get(card_id)
        thread = state["threads"].get(key) if key else None
        if not thread:
            continue
        for reaction in message.get("reactions") or []:
            if not isinstance(reaction, dict) or str(reaction.get("userId") or "") != me["id"]:
                continue
            signature = f"{card_id}|{reaction.get('reactionType')}|{reaction.get('createdDateTime')}"
            if signature in state["reactions_seen"]:
                continue
            state["reactions_seen"].append(signature)
            kind = reaction_kind(str(reaction.get("reactionType") or ""))
            status = thread.get("status")
            if kind == "mute":
                thread.update(muted=True, status="muted")
                changes.update(card_id, render_closed(thread, "muted", now))
                notes.append(f"muted {key}")
            elif kind == "up" and status in ("skipped", "no_answer", "failed", "read", "dropped"):
                if status == "skipped":
                    state["gate_examples"].append({
                        "message": one_line(thread.get("question") or thread.get("preview") or "", 200),
                        "gate_said": f"skip ({one_line(thread.get('gate_reason') or '', 100)})",
                        "user_wanted": "research",
                    })
                thread.update(status="requested", no_followups=False, superseded=False)
                notes.append(f"research requested for {key}")
            elif kind == "up" and status == "drafted":
                thread["feedback"].append({"at": to_iso(now), "rating": "good"})
                notes.append(f"good draft {key}")
            elif kind == "down" and status in ("drafted", "no_answer"):
                thread["feedback"].append({"at": to_iso(now), "rating": "bad"})
                thread["no_followups"] = True
                state["gate_examples"].append({
                    "message": one_line(thread.get("question") or "", 200),
                    "gate_said": "research",
                    "user_wanted": "not worth researching",
                })
                notes.append(f"bad draft {key}")
            if kind:
                record_history(state, f"reaction_{kind}", key)
    return notes


def scan_chats(state: dict, cfg: dict, m365: M365, cache: TeamsCache, chats: list[dict], now,
               *, baseline: bool, initial_since: str) -> int:
    """Open threads for new 1:1 messages. Returns how many chats were fetched."""
    me = cfg["me"]
    fetched = 0
    for chat in chats:
        chat_id = str(chat.get("id") or "")
        kind = chat_kind(chat_id)
        preview = chat.get("lastMessagePreview") if isinstance(chat.get("lastMessagePreview"), dict) else {}
        preview_at = str(preview.get("createdDateTime") or "")
        if not chat_id or kind == "self" or not preview_at:
            continue
        watermark = state["chat_watermarks"].get(chat_id) or initial_since
        state["chat_watermarks"][chat_id] = max(preview_at, watermark)
        if baseline or preview_at <= watermark:
            continue
        if kind != "oneOnOne" or not cfg.get("include_direct", True):
            continue
        if str(preview.get("from") or "") == me["name"]:
            continue  # you spoke last; the cleanup pass closes any open thread
        messages = chat_messages_or_empty(m365, chat_id)
        fetched += 1
        last_mine, before, after = split_after_mine(messages, me["id"])
        after = [m for m in after if str(m.get("createdDateTime") or "") > watermark]
        if not after:
            continue
        sender = sender_of(after[-1])
        name = str(sender.get("displayName") or "Someone")
        warm_cache(cache, name, chat_id, "oneOnOne", [me["name"], name], messages, me)
        record_trigger(state, f"chat:{chat_id}", {
            "source": "chat", "kind": "direct", "chat_id": chat_id, "label": name, "sender": name,
            "sender_id": str(sender.get("id") or ""),
        }, {
            "id": str(after[-1].get("id") or ""),
            "trigger_at": str(after[-1].get("createdDateTime") or ""),
            "question": clip("\n".join(message_text(m) for m in after), 1500),
            "preview": one_line(message_text(after[-1]), 200),
            "context": transcript(before, me["id"]),
            "unread": bool(chat.get("hasUnreadMessages")),
            "reply": {"type": "teams_chat", "chat_id": chat_id},
            "web_link": chat_link(chat_id),
        }, now)
    return fetched


def chat_messages_or_empty(m365: M365, chat_id: str) -> list[dict]:
    try:
        return m365.chat_messages(chat_id, top=15)
    except AuthError:
        raise
    except Exception:  # noqa: BLE001 - one unreadable chat must not stop the poll
        return []


def warm_cache(cache: TeamsCache, label: str, chat_id: str, chat_type: str, members: list[str] | None,
               messages: list[dict], me: dict) -> None:
    if not cache.enabled:
        return
    cache.upsert_chat(label, chat_id, chat_type, members)
    rows = []
    for message in messages:
        if not is_human(message):
            continue
        body = message.get("body") if isinstance(message.get("body"), dict) else {}
        raw = str(body.get("content") or "")
        rows.append({
            "id": str(message.get("id") or ""),
            "sender": str(sender_of(message).get("displayName") or ""),
            "content": message_text(message),
            "timestamp": str(message.get("createdDateTime") or ""),
            "raw_html": raw if str(body.get("contentType") or "").lower() == "html" else None,
        })
    cache.store_messages(label, rows)


def scan_mentions(state: dict, cfg: dict, m365: M365, cache: TeamsCache, chat_index: dict, now,
                  *, baseline: bool, initial_since: str) -> int:
    """Open threads for @mentions in group chats and channels. Returns how many were new."""
    me = cfg["me"]
    since_date = (now - timedelta(days=MENTION_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    seen = state.setdefault("mention_seen", [])
    new = 0
    team_map: dict[str, str] | None = None
    for hit in m365.mention_hits(since_date):
        resource = hit.get("resource") if isinstance(hit.get("resource"), dict) else {}
        message_id = str(resource.get("id") or "")
        created = str(resource.get("createdDateTime") or "")
        if not message_id or message_id in seen:
            continue
        remember(seen, message_id)
        sender = (resource.get("from") or {}).get("emailAddress") or {}
        if baseline or created < initial_since or str(sender.get("address") or "").lower() == me["upn"].lower():
            continue
        channel_id = str((resource.get("channelIdentity") or {}).get("channelId") or "")
        chat_id = str(resource.get("chatId") or "")
        name = str(sender.get("name") or "Someone")
        summary = html_to_text(re.sub(r"</?c\d+>", "", str(hit.get("summary") or "")))
        if channel_id:
            root = parent_message_id(str(resource.get("webLink") or "")) or message_id
            if team_map is None:
                team_map = {**channel_team_map(cache.export()), **state["channel_teams"]} if cache.enabled \
                    else dict(state["channel_teams"])
            team_id = team_map.get(channel_id, "")
            context, question = "", summary
            if team_id:
                try:
                    replies = m365.channel_replies(team_id, channel_id, root)
                except AuthError:
                    raise
                except Exception:  # noqa: BLE001
                    replies = []
                ordered = sorted((m for m in replies if is_human(m)), key=lambda m: str(m.get("createdDateTime") or ""))
                mine = [m for m in ordered if sender_of(m).get("id") == me["id"] and str(m.get("createdDateTime") or "") > created]
                if mine:
                    continue  # already answered in the thread
                match = next((m for m in ordered if str(m.get("id")) == message_id), None)
                question = message_text(match) if match else summary
                context = transcript([m for m in ordered if m is not match][-8:], me["id"])
            record_trigger(state, f"channel:{channel_id}:{root}", {
                "source": "channel", "kind": "mention", "channel_id": channel_id, "team_id": team_id,
                "root_id": root, "label": "a channel", "sender": name,
            }, {
                "id": message_id, "trigger_at": created, "question": clip(question, 1500),
                "preview": one_line(question, 200), "context": context, "unread": True,
                "reply": {"type": "teams_channel"}, "web_link": str(resource.get("webLink") or ""),
            }, now)
            new += 1
        elif chat_id and chat_kind(chat_id) in ("group", "meeting"):
            messages = chat_messages_or_empty(m365, chat_id)
            last_mine, before, after = split_after_mine(messages, me["id"])
            if last_mine and last_mine > created:
                continue  # you already spoke after the mention
            mention = next((m for m in messages if str(m.get("id")) == message_id), None)
            question_parts = [message_text(mention)] if mention else [summary]
            question_parts += [message_text(m) for m in after if m is not mention
                               and sender_of(m).get("displayName") == name and str(m.get("createdDateTime") or "") > created]
            info = chat_index.get(chat_id, {})
            label = str(info.get("topic") or "a group chat")
            if info.get("topic"):
                warm_cache(cache, label, chat_id, "group", None, messages, me)
            record_trigger(state, f"chat:{chat_id}", {
                "source": "chat", "kind": "mention", "chat_id": chat_id, "label": label, "sender": name,
            }, {
                "id": message_id, "trigger_at": created, "question": clip("\n".join(question_parts), 1500),
                "preview": one_line(question_parts[0], 200),
                "context": transcript([m for m in before + after if m is not mention][-8:], me["id"]),
                "unread": bool(info.get("unread", True)),
                "reply": {"type": "teams_chat", "chat_id": chat_id},
                "web_link": str(resource.get("webLink") or chat_link(chat_id)),
            }, now)
            new += 1
    return new


def mail_since(state: dict, now, initial_since: str) -> str:
    candidates = [parse_iso(state.get("mail_watermark")) or parse_iso(initial_since) or now]
    for thread in state["threads"].values():
        if thread.get("source") == "mail" and thread.get("status") in ACTIVE | CARD_OPEN:
            started = parse_iso(thread.get("trigger_at"))
            if started:
                candidates.append(started)
    since = min(candidates) - MAIL_OVERLAP
    return to_iso(max(since, now - MAIL_MAX_LOOKBACK))


def is_candidate_mail(message: dict, me: dict, *, internal_only: bool) -> bool:
    sender = str(((message.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()
    if not sender or sender == me["upn"].lower() or message.get("isDraft"):
        return False
    if str(message.get("inferenceClassification") or "focused").lower() != "focused":
        return False
    if me["upn"].lower() not in addresses(message.get("toRecipients")):
        return False
    if _AUTOMATED_SENDER.search(sender):
        return False
    if internal_only and me.get("domain") and not sender.endswith("@" + me["domain"]) \
            and not sender.endswith("." + me["domain"]):
        return False
    return True


def scan_mail(state: dict, cfg: dict, m365: M365, now, *, baseline: bool, initial_since: str) -> tuple[int, dict]:
    """Open threads for new mail to you. Returns (new count, message id -> isRead for open threads)."""
    me = cfg["me"]
    since = mail_since(state, now, initial_since)
    query = (f"?$filter=receivedDateTime ge {since}&$top=10"
             "&$select=id,conversationId,subject,from,toRecipients,receivedDateTime,isRead,isDraft,"
             "bodyPreview,webLink,inferenceClassification")
    messages = m365.mail_query(query)
    read_state = {str(m.get("id")): bool(m.get("isRead")) for m in messages}
    seen = state.setdefault("mail_seen", [])
    watermark = str(state.get("mail_watermark") or initial_since)
    new = 0
    for message in sorted(messages, key=lambda m: str(m.get("receivedDateTime") or "")):
        message_id = str(message.get("id") or "")
        received = str(message.get("receivedDateTime") or "")
        if not message_id or message_id in seen:
            continue
        remember(seen, message_id)
        if baseline or received < watermark or not is_candidate_mail(message, me, internal_only=cfg.get("internal_mail_only", True)):
            continue
        sender = (message.get("from") or {}).get("emailAddress") or {}
        name = str(sender.get("name") or sender.get("address") or "Someone")
        preview = str(message.get("bodyPreview") or "")
        record_trigger(state, f"mail:{message.get('conversationId') or message_id}", {
            "source": "mail", "kind": "mail", "conversation_id": str(message.get("conversationId") or ""),
            "label": name, "sender": name, "sender_upn": str(sender.get("address") or ""),
        }, {
            "id": message_id, "trigger_at": received, "question": clip(preview, 1500),
            "preview": one_line(preview, 200), "subject": str(message.get("subject") or ""),
            "context": "", "unread": not bool(message.get("isRead")),
            "reply": {"type": "mail", "message_id": message_id}, "web_link": str(message.get("webLink") or ""),
        }, now)
        new += 1
    latest = max((str(m.get("receivedDateTime") or "") for m in messages), default="")
    state["mail_watermark"] = max(watermark, latest) if latest else (watermark or to_iso(now))
    return new, read_state


def my_mail_replies(state: dict, cfg: dict, m365: M365) -> dict[str, str]:
    """conversation id -> latest time you sent a (non-draft) message, for open mail threads."""
    open_threads = [t for t in state["threads"].values()
                    if t.get("source") == "mail" and t.get("status") in ACTIVE | CARD_OPEN]
    if not open_threads:
        return {}
    since = min(str(t.get("trigger_at") or "") for t in open_threads)
    upn = cfg["me"]["upn"].replace("'", "''")
    sent = m365.mail_query(f"?$filter=from/emailAddress/address eq '{upn}' and receivedDateTime ge {since}"
                           "&$top=50&$select=conversationId,receivedDateTime,isDraft")
    latest: dict[str, str] = {}
    for message in sent:
        if message.get("isDraft"):
            continue
        conv, at = str(message.get("conversationId") or ""), str(message.get("receivedDateTime") or "")
        latest[conv] = max(latest.get(conv, ""), at)
    return latest


def cleanup(state: dict, cfg: dict, chat_index: dict, mail_read: dict, mail_replies: dict,
            changes: Changes, now) -> None:
    """Close threads you replied to or read since the monitor last looked."""
    me = cfg["me"]
    for thread in state["threads"].values():
        status = thread.get("status")
        if status not in ACTIVE | CARD_OPEN:
            continue
        trigger_at = str(thread.get("trigger_at") or "")
        if thread.get("source") == "chat":
            info = chat_index.get(str(thread.get("chat_id") or ""))
            if not info:
                continue
            if info.get("preview_from") == me["name"] and str(info.get("preview_at") or "") > trigger_at:
                close_thread(state, thread, "replied", changes, now, cooldown_seconds=cfg["cooldown_seconds"])
            elif not info.get("unread") and status in ("pending", "skipped"):
                close_thread(state, thread, "read", changes, now)
            else:
                thread["unread"] = bool(info.get("unread"))
        elif thread.get("source") == "mail":
            if mail_replies.get(str(thread.get("conversation_id") or ""), "") > trigger_at:
                close_thread(state, thread, "replied", changes, now, cooldown_seconds=cfg["cooldown_seconds"])
                continue
            message_id = str((thread.get("reply") or {}).get("message_id") or "")
            if message_id in mail_read:
                thread["unread"] = not mail_read[message_id]
                if mail_read[message_id] and status in ("pending", "skipped"):
                    close_thread(state, thread, "read", changes, now)


def live_run_ids() -> set[str] | None:
    try:
        proc = subprocess.run(["conductor", "status", "--json", "--live"], capture_output=True, text=True, timeout=20)
        payload = json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    return {str(e.get("run_id")) for e in payload.get("running") or [] if isinstance(e, dict) and e.get("run_id")}


def reconcile_research(state: dict, changes: Changes, now, live: set[str] | None) -> int:
    """Fail research runs that died without delivering. Returns how many are still live."""
    running = 0
    for thread in state["threads"].values():
        if thread.get("status") != "researching":
            continue
        age = seconds_since(thread.get("research_started_at"), now) or 0
        alive = live is None or thread.get("run_id") in live or age < 120
        if alive and age < 4 * STALE_RESEARCH_SECONDS:
            running += 1
            continue
        if not alive or age >= 4 * STALE_RESEARCH_SECONDS:
            thread["status"] = "failed"
            changes.update(thread.get("card_id", ""),
                           render_closed(thread, "failed", now, "the research run ended without a result"))
            record_history(state, "research_lost", thread["key"], run_id=thread.get("run_id"))
    return running


def select_for_gate(state: dict, settle_seconds: int, now) -> list[dict]:
    """Pending threads that have been quiet for `settle` and are still unread."""
    batch = []
    for thread in sorted(state["threads"].values(), key=lambda t: str(t.get("last_other_at") or "")):
        if thread.get("status") != "pending" or thread.get("muted"):
            continue
        if thread.get("unread") is False:
            continue
        quiet = seconds_since(thread.get("last_other_at"), now)
        if quiet is None or quiet < settle_seconds:
            continue
        batch.append(thread)
        if len(batch) >= MAX_GATE_BATCH:
            break
    return batch


def gate_item(thread: dict) -> dict:
    return {
        "key": thread["key"],
        "kind": thread.get("kind"),
        "sender": thread.get("sender"),
        "where": thread.get("subject") if thread.get("kind") == "mail" else thread.get("label"),
        "message": clip(str(thread.get("question") or ""), 1200),
        "earlier": clip(str(thread.get("context") or ""), 1200),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def poll_delay_seconds(state: dict, session_id: str, interval: int, now) -> float:
    if interval <= 0 or not session_id or state.get("last_poll_session_id") != session_id:
        return 0.0
    elapsed = seconds_since(state.get("last_poll_at"), now)
    return 0.0 if elapsed is None else max(0.0, min(float(interval), interval - elapsed))


def run_cycle(state: dict, cfg: dict, m365: M365, cache: TeamsCache, now, *, dry_run: bool) -> dict:
    first_run = not state["initialized_at"]
    baseline = first_run and not cfg.get("catch_up") and not dry_run
    initial_since = state["initialized_at"] or to_iso(now if baseline else now - LOOKBACK_FIRST_RUN)
    changes = Changes()
    notes: list[str] = []
    history_mark = len(state["history"])

    if state["cards"]:
        cards = m365.chat_messages(SELF_CHAT_ID, top=50, include="reactions")
        notes += apply_reactions(state, cfg["me"], cards, changes, utc_now())

    chats = m365.list_chats()
    chat_index = {
        str(c.get("id")): {
            "topic": str(c.get("topic") or ""),
            "unread": bool(c.get("hasUnreadMessages")),
            "preview_from": str((c.get("lastMessagePreview") or {}).get("from") or ""),
            "preview_at": str((c.get("lastMessagePreview") or {}).get("createdDateTime") or ""),
        }
        for c in chats if c.get("id")
    }
    fetched = scan_chats(state, cfg, m365, cache, chats, now, baseline=baseline, initial_since=initial_since)
    mentions = scan_mentions(state, cfg, m365, cache, chat_index, now, baseline=baseline,
                             initial_since=initial_since) if cfg.get("include_mentions", True) else 0
    mail_new, mail_read, mail_replies = 0, {}, {}
    if cfg.get("include_mail", True):
        mail_new, mail_read = scan_mail(state, cfg, m365, now, baseline=baseline, initial_since=initial_since)
        mail_replies = my_mail_replies(state, cfg, m365)
    cleanup(state, cfg, chat_index, mail_read, mail_replies, changes, now)

    researching = 0
    if any(t.get("status") == "researching" for t in state["threads"].values()):
        researching = reconcile_research(state, changes, now, live_run_ids())

    batch = select_for_gate(state, cfg["settle_seconds"], now)
    if not dry_run:
        for thread in batch:
            thread["status"] = "gating"
    requested = [t for t in state["threads"].values() if t.get("status") in ("requested", "queued")]

    card_errors = 0
    if not dry_run:
        for card_id in changes.deletes:
            try:
                m365.delete_card(card_id)
            except Exception:  # noqa: BLE001 - a missing card is not worth failing the poll
                card_errors += 1
        for card_id, content in changes.updates.items():
            try:
                m365.update_card(card_id, content)
            except Exception:  # noqa: BLE001
                card_errors += 1

    pending = sum(1 for t in state["threads"].values() if t.get("status") == "pending")
    events = [str(e.get("event")) for e in state["history"][history_mark:]]
    opened = events.count("trigger")
    closed = sum(1 for e in events if e.startswith("closed_"))
    parts = [f"{len(chats)} chats ({fetched} fetched)", f"{mentions} new mention(s)"]
    if cfg.get("include_mail", True):
        parts.append(f"{mail_new} new mail")
    parts.append(f"{opened} thread(s) opened, {closed} closed as answered or read")
    parts.append(f"{pending} settling, {len(batch)} to gate, {len(requested)} queued, {researching} researching")
    if notes:
        parts.append("; ".join(notes))
    if card_errors:
        parts.append(f"{card_errors} card update(s) failed")
    if cache.errors:
        parts.append(f"{cache.errors} cache error(s)")
    return {
        "baseline": baseline,
        "gate_batch": [gate_item(t) for t in batch],
        "research_ready": len(requested),
        "researching": researching,
        "detail": "; ".join(parts),
    }


def main() -> None:
    cfg = read_stdin_json()
    state_path = Path(str(cfg.get("state_file") or ""))
    session_id = str(cfg.get("session_id") or "")
    dry_run = bool(cfg.get("dry_run"))
    max_polls = int(cfg.get("max_polls") or 0)

    with state_lock(state_path):
        state = load_state(state_path)
        if state.get("last_poll_session_id") != session_id:
            state["session_polls"] = 0
            # Threads left mid-gate by a stopped session go back to settling.
            for thread in state["threads"].values():
                if thread.get("status") == "gating":
                    thread["status"] = "pending"
            if not dry_run:
                save_state(state_path, state)

    if max_polls and state["session_polls"] >= max_polls:
        emit({"ok": True, "should_stop": True, "gate_batch": [], "gate_examples": [], "research_ready": 0,
              "session_polls": state["session_polls"], "consecutive_errors": 0,
              "summary": f"Stopped after {state['session_polls']} poll(s)."})

    delay = poll_delay_seconds(state, session_id, int(cfg.get("poll_interval_seconds") or 0), utc_now())
    if delay > 0:
        time.sleep(delay)

    cache = TeamsCache(str(cfg.get("cache_script") or ""))
    m365 = M365()
    try:
        with state_lock(state_path):
            state = load_state(state_path)
            now = utc_now()
            result = run_cycle(state, cfg, m365, cache, now, dry_run=dry_run)
            state["initialized_at"] = state["initialized_at"] or to_iso(now)
            state["session_polls"] = int(state["session_polls"]) + 1
            state["last_poll_session_id"] = session_id
            state["last_poll_at"] = to_iso(now)
            state["consecutive_errors"] = 0
            if not dry_run:
                save_state(state_path, state)
        polls = state["session_polls"]
        summary = f"Poll #{polls}: {result['detail']}."
        if result["baseline"]:
            summary = f"Poll #{polls}: baselined existing chats, mentions and mail; only new messages count from now on."
        if dry_run:
            summary = "[dry-run] " + summary
        emit({
            "ok": True,
            "should_stop": dry_run or (bool(max_polls) and polls >= max_polls),
            "gate_batch": result["gate_batch"],
            "gate_examples": state["gate_examples"],
            "research_ready": result["research_ready"],
            "session_polls": polls,
            "consecutive_errors": 0,
            "auth_error": False,
            "summary": summary,
        })
    except Exception as exc:  # noqa: BLE001 - every failure is reported and counted
        with state_lock(state_path):
            state = load_state(state_path)
            errors = int(state.get("consecutive_errors") or 0) + 1
            state["consecutive_errors"] = errors
            state["last_poll_session_id"] = session_id
            state["last_poll_at"] = to_iso(utc_now())
            if not dry_run:
                save_state(state_path, state)
        emit({"ok": False, "should_stop": False, "gate_batch": [], "gate_examples": [], "research_ready": 0,
              "session_polls": int(state.get("session_polls") or 0), "consecutive_errors": errors,
              "auth_error": isinstance(exc, AuthError),
              "error": f"{type(exc).__name__}: {exc}",
              "summary": f"Poll failed ({errors}/{MAX_CONSECUTIVE_ERRORS}): {exc}"})
    finally:
        m365.close()


if __name__ == "__main__":
    main()

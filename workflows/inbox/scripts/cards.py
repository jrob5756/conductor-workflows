#!/usr/bin/env python3
"""Self-chat cards: one HTML message per thread, edited in place as it moves through its states.

Everything taken from a message (names, text, subjects, drafts, source
labels) is untrusted and HTML-escaped. Links are allowed only for http(s)
URLs.
"""

from __future__ import annotations

from datetime import datetime
import html
from urllib.parse import quote, urlencode, urlparse

from common import clip, format_duration, format_tokens, one_line, parse_iso

TEAMS_DEEP_LINK_LIMIT = 1900
REACTIONS = "react 👍 good / 👎 bad / 🔇 mute"


def esc(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def safe_url(url: object) -> str:
    text = str(url or "").strip()
    parsed = urlparse(text)
    return text if parsed.scheme in ("http", "https") and parsed.netloc else ""


def link(url: object, label: object) -> str:
    target = safe_url(url)
    return f'<a href="{esc(target)}">{esc(label)}</a>' if target else esc(label)


def paragraphs(text: str) -> str:
    return "<br>".join(esc(line) for line in text.strip().splitlines())


def teams_reply_link(chat_id: str, draft: str) -> tuple[str, bool]:
    """Deep link that opens the chat with `draft` in the compose box. Returns (url, trimmed)."""
    base = f"https://teams.microsoft.com/l/chat/{quote(chat_id, safe='')}/conversations?"
    text, trimmed = draft.strip(), False
    url = base + urlencode({"message": text})
    while len(url) > TEAMS_DEEP_LINK_LIMIT and text:
        text, trimmed = text[: int(len(text) * 0.9)].rstrip(), True
        url = base + urlencode({"message": text + "…"})
    return url, trimmed


def relative_age(value: object, now: datetime) -> str:
    then = parse_iso(value)
    if then is None:
        return ""
    seconds = (now - then).total_seconds()
    if seconds < 90:
        return "just now"
    return f"{format_duration(seconds)} ago"


def where(thread: dict) -> str:
    kind = thread.get("kind")
    if kind == "direct":
        return "in a 1:1"
    if kind == "mail":
        return f"by email · {esc(one_line(thread.get('subject') or '(no subject)', 90))}"
    label = thread.get("label") or ("a channel" if thread.get("source") == "channel" else "a group chat")
    return f"in {esc(one_line(label, 60))}"


def header(thread: dict, now: datetime) -> str:
    age = relative_age(thread.get("trigger_at"), now)
    sender = esc(thread.get("sender") or "Someone")
    open_link = link(thread.get("web_link"), "open") if safe_url(thread.get("web_link")) else ""
    bits = [f"<b>{sender}</b> {where(thread)}"]
    if age:
        bits.append(esc(age))
    if open_link:
        bits.append(open_link)
    return f"<p>{' &middot; '.join(bits)}</p>"


def question(thread: dict) -> str:
    text = thread.get("question") or thread.get("preview") or ""
    return f"<blockquote>{paragraphs(clip(text, 600))}</blockquote>" if text else ""


def usage_line(usage: dict) -> str:
    bits = []
    if usage.get("model"):
        bits.append(esc(usage["model"]))
    if usage.get("tokens"):
        bits.append(esc(format_tokens(int(usage["tokens"]))))
    if usage.get("elapsed"):
        bits.append(esc(format_duration(float(usage["elapsed"]))))
    return " &middot; ".join(bits)


def sources_list(sources: list) -> str:
    items = []
    for source in sources or []:
        if not isinstance(source, dict):
            continue
        label = one_line(source.get("label") or source.get("url") or "", 120)
        if not label:
            continue
        note = one_line(source.get("note") or "", 160)
        items.append(f"<li>{link(source.get('url'), label)}{': ' + esc(note) if note else ''}</li>")
    return f"<p><b>Sources</b></p><ul>{''.join(items)}</ul>" if items else ""


def checked_line(checked: list) -> str:
    entries = [one_line(str(item), 140) for item in checked or [] if str(item).strip()]
    return f"<p><b>Also checked</b>: {esc('; '.join(entries))}</p>" if entries else ""


def footer(run_id: str = "") -> str:
    return f"<p><i>Run {esc(run_id)} &middot; replay with <code>conductor replay</code></i></p>" if run_id else ""


def render_skipped(thread: dict, reason: str, now: datetime) -> str:
    preview = one_line(thread.get("question") or thread.get("preview") or "", 140)
    return (
        f"<p>⏸ <b>{esc(thread.get('sender') or 'Someone')}</b> {where(thread)} &middot; &ldquo;{esc(preview)}&rdquo;</p>"
        f"<p><i>Skipped: {esc(one_line(reason, 140))} &middot; react 👍 to research anyway, 🔇 to mute</i></p>"
    )


def render_queued(thread: dict, why: str, now: datetime) -> str:
    return header(thread, now) + question(thread) + f"<p>⏳ <b>Queued</b> &middot; {esc(why)}</p>"


def render_researching(thread: dict, now: datetime, dashboard_url: str = "") -> str:
    view = f" &middot; {link(dashboard_url, 'View research')}" if safe_url(dashboard_url) else ""
    return header(thread, now) + question(thread) + f"<p>🔍 <b>Researching</b>{view}</p>"


def render_draft(thread: dict, result: dict, usage: dict, now: datetime, *, run_id: str = "") -> str:
    draft = str(result.get("draft") or "").strip()
    confidence = esc(result.get("confidence") or "unknown")
    stats = usage_line(usage)
    status = f"<p>✅ <b>Draft ready</b> &middot; confidence {confidence}{' &middot; ' + stats if stats else ''}</p>"
    actions: list[str] = []
    note = ""
    if thread.get("reply", {}).get("type") == "teams_chat":
        url, trimmed = teams_reply_link(str(thread["reply"]["chat_id"]), draft)
        actions.append(link(url, "Open reply"))
        if trimmed:
            note = "<p><i>The reply link carries a shortened draft; copy the full text above.</i></p>"
    elif thread.get("reply", {}).get("type") == "mail":
        status = (f"<p>✅ <b>Draft saved in Outlook</b> &middot; confidence {confidence}"
                  f"{' &middot; ' + stats if stats else ''}</p>")
        actions.append(link(thread.get("web_link"), "Open email"))
    else:
        actions.append(link(thread.get("web_link"), "Open thread"))
    actions.append(REACTIONS)
    return (
        header(thread, now) + question(thread) + status
        + f"<blockquote>{paragraphs(draft)}</blockquote>" + note
        + sources_list(result.get("sources") or []) + checked_line(result.get("checked") or [])
        + f"<p>{' &middot; '.join(a for a in actions if a)}</p>" + footer(run_id)
    )


def render_no_answer(thread: dict, result: dict, usage: dict, now: datetime, *, run_id: str = "") -> str:
    stats = usage_line(usage)
    summary = one_line(result.get("summary") or "", 300)
    return (
        header(thread, now) + question(thread)
        + f"<p>🤷 <b>Couldn't find a solid answer</b>{' &middot; ' + stats if stats else ''}</p>"
        + (f"<p>{esc(summary)}</p>" if summary else "")
        + sources_list(result.get("sources") or []) + checked_line(result.get("checked") or [])
        + f"<p><i>react 👍 to try again, 🔇 to mute</i></p>" + footer(run_id)
    )


def render_closed(thread: dict, status: str, now: datetime, detail: str = "") -> str:
    icons = {
        "replied": ("✔", "You replied"),
        "dropped": ("↩", "Dropped: you answered first"),
        "read": ("✔", "Handled: you read it"),
        "muted": ("🔇", "Muted: no more drafts for this thread"),
        "failed": ("⚠", "Research failed"),
    }
    icon, label = icons.get(status, ("✔", "Handled"))
    preview = one_line(thread.get("question") or thread.get("preview") or "", 100)
    extra = f" &middot; {esc(one_line(detail, 200))}" if detail else ""
    retry = " &middot; <i>react 👍 to retry</i>" if status == "failed" else ""
    return (f"<p>{icon} <b>{esc(label)}</b>{extra}{retry}</p>"
            f"<p><i>{esc(thread.get('sender') or 'Someone')} {where(thread)} &middot; &ldquo;{esc(preview)}&rdquo;</i></p>")

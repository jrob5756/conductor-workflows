#!/usr/bin/env python3
"""Shared helpers for the inbox workflows: durations, JSON I/O, the state store and HTML cleanup."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

STATE_VERSION = 1
SELF_CHAT_ID = "48:notes"
MAX_CONSECUTIVE_ERRORS = 5
MAX_WAIT_SECONDS = 86400
MAX_HISTORY = 200
MAX_HANDLED_IDS = 30
MAX_GATE_EXAMPLES = 8

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)([smhd])", re.IGNORECASE)


def parse_duration_seconds(value: object, *, allow_zero: bool = True, max_seconds: int | None = None) -> int:
    """Parse '5m', '1h30m', '90s' or a plain number of seconds."""
    if isinstance(value, bool):
        raise ValueError(f"Duration must be a string or number, not boolean: {value!r}")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("Duration cannot be empty.")
        try:
            seconds = float(text)
        except ValueError:
            pos, total = 0, 0.0
            for match in _TOKEN_RE.finditer(text):
                if match.start() != pos:
                    raise ValueError(f"Invalid duration syntax: {value!r}") from None
                total += float(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]
                pos = match.end()
            if pos != len(text) or pos == 0:
                raise ValueError(f"Invalid duration syntax: {value!r}") from None
            seconds = total
    else:
        raise ValueError(f"Unsupported duration value: {value!r}")
    if seconds < 0:
        raise ValueError(f"Duration cannot be negative: {value!r}")
    whole = int(round(seconds))
    if not allow_zero and whole <= 0:
        raise ValueError(f"Duration must be greater than 0: {value!r}")
    if max_seconds is not None and whole > max_seconds:
        raise ValueError(f"Duration {value!r} ({whole}s) exceeds the maximum of {max_seconds}s.")
    return whole


def parse_non_negative_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative integer, not boolean.")
    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a non-negative integer (got {value!r}).") from exc
    if not numeric.is_integer() or numeric < 0:
        raise ValueError(f"{name} must be a non-negative integer (got {value!r}).")
    return int(numeric)


def format_duration(seconds: float) -> str:
    remaining = max(0, int(round(seconds)))
    if remaining < 60:
        return f"{remaining}s"
    hours, remaining = divmod(remaining, 3600)
    minutes, secs = divmod(remaining, 60)
    parts = [f"{hours}h"] if hours else []
    if minutes:
        parts.append(f"{minutes}m")
    if secs and not hours:
        parts.append(f"{secs}s")
    return " ".join(parts)


def format_tokens(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M tokens"
    if tokens >= 1000:
        return f"{round(tokens / 1000)}k tokens"
    return f"{tokens} tokens"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    # Graph sometimes returns 7-digit fractional seconds, which fromisoformat rejects before 3.11.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def seconds_since(value: object, now: datetime) -> float | None:
    parsed = parse_iso(value)
    return None if parsed is None else (now - parsed).total_seconds()


def emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload))
    sys.exit(0)


def read_stdin_json() -> dict:
    raw = sys.stdin.read().strip()
    value = json.loads(raw) if raw else {}
    if not isinstance(value, dict):
        raise ValueError("stdin must be a JSON object.")
    return value


# ---------------------------------------------------------------------------
# State store
# ---------------------------------------------------------------------------

def default_state_path() -> Path:
    return Path.home() / ".conductor" / "inbox-monitor" / "state.json"


def requests_dir(state_path: Path) -> Path:
    return state_path.parent / "requests"


def thread_slug(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def empty_state() -> dict:
    return {
        "version": STATE_VERSION,
        "initialized_at": "",
        "session_polls": 0,
        "last_poll_session_id": "",
        "last_poll_at": "",
        "consecutive_errors": 0,
        # chat id -> ISO time of the newest message already looked at
        "chat_watermarks": {},
        "mail_watermark": "",
        # Message ids already looked at (search results can arrive late, so ids, not times)
        "mention_seen": [],
        "mail_seen": [],
        # thread key -> thread record (see poll.new_thread)
        "threads": {},
        # self-chat card message id -> thread key
        "cards": {},
        # "<card id>|<emoji>|<created>" reactions already applied
        "reactions_seen": [],
        # ISO start times of research runs, for the hourly cap
        "research_starts": [],
        # Recent overrides of the gate, fed back to it as examples
        "gate_examples": [],
        # channel id -> team id, learned from the teams cache
        "channel_teams": {},
        "totals": {"gate_tokens": 0, "research_tokens": 0, "researched": 0, "skipped": 0, "drafted": 0},
        "history": [],
    }


def _normalize(data: object) -> dict:
    base = empty_state()
    if not isinstance(data, dict):
        return base
    for key, default in base.items():
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, type(default)):
            continue
        base[key] = value
    return base


def load_state(path: Path) -> dict:
    if not path.is_file():
        return empty_state()
    try:
        return _normalize(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return empty_state()


def write_private(path: Path, text: str) -> None:
    """Atomically write a file readable only by the current user."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_state(path: Path, state: dict) -> None:
    state["history"] = state["history"][-MAX_HISTORY:]
    state["reactions_seen"] = state["reactions_seen"][-500:]
    state["gate_examples"] = state["gate_examples"][-MAX_GATE_EXAMPLES:]
    live = {key for key, thread in state["threads"].items() if isinstance(thread, dict)}
    state["cards"] = {cid: key for cid, key in state["cards"].items() if key in live}
    write_private(path, json.dumps(state, indent=2, sort_keys=True) + "\n")


@contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """Serialize read-modify-write access to the state file across the monitor and answer runs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with open(lock_path, "a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def record_history(state: dict, event: str, key: str = "", **details: object) -> None:
    state["history"].append({"at": to_iso(utc_now()), "event": event, "thread": key, **details})


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

_BLOCK_TAGS = re.compile(r"<\s*(br|/p|/div|/li|/h\d|/tr|/blockquote)\b[^>]*>", re.IGNORECASE)
_LI_TAG = re.compile(r"<\s*li\b[^>]*>", re.IGNORECASE)
_ANY_TAG = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"[ \t\u00a0]+")
_BLANK_LINES = re.compile(r"\n\s*\n+")


def html_to_text(value: object) -> str:
    """Flatten a Teams or Outlook HTML body to readable plain text."""
    text = str(value or "")
    text = re.sub(r"<(script|style)\b.*?</\1>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<attachment\b[^>]*>\s*</attachment>", "[attachment]", text, flags=re.IGNORECASE)
    text = _BLOCK_TAGS.sub("\n", text)
    text = _LI_TAG.sub("\n- ", text)
    text = _ANY_TAG.sub("", text)
    text = html.unescape(text)
    text = _SPACES.sub(" ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    return _BLANK_LINES.sub("\n\n", text).strip()


def clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def one_line(text: str, limit: int = 160) -> str:
    return clip(" ".join(str(text or "").split()), limit)

#!/usr/bin/env python3
"""Persistent JSON state store for pr-monitor."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

STATE_VERSION = 1
MAX_SPAWN_HISTORY = 100


def default_state_path(host: str, name_with_owner: str) -> Path:
    """Return the default persistent state path outside the git working tree."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "__", f"{host}__{name_with_owner}".strip("/"))
    return Path.home() / ".conductor" / "pr-monitor" / f"{slug}.json"


def empty_state(name_with_owner: str) -> dict[str, object]:
    return {
        "version": STATE_VERSION,
        "repository": name_with_owner,
        "initialized_at": "",
        "last_session_id": "",
        "session_polls": 0,
        "consecutive_errors": 0,
        "last_poll_session_id": "",
        "last_poll_at": "",
        "spawned_total": 0,
        "prs": {},
        "spawn_history": [],
    }


def _normalize_state(data: object, name_with_owner: str) -> dict[str, object]:
    base = empty_state(name_with_owner)
    if not isinstance(data, dict):
        return base
    for key in (
        "initialized_at",
        "last_session_id",
        "session_polls",
        "consecutive_errors",
        "last_poll_session_id",
        "last_poll_at",
        "spawned_total",
        "prs",
        "spawn_history",
    ):
        if key in data:
            base[key] = data[key]
    if not isinstance(base["prs"], dict):
        base["prs"] = {}
    if not isinstance(base["spawn_history"], list):
        base["spawn_history"] = []
    if not isinstance(base["session_polls"], int) or isinstance(base["session_polls"], bool):
        base["session_polls"] = 0
    if not isinstance(base["consecutive_errors"], int) or isinstance(base["consecutive_errors"], bool):
        base["consecutive_errors"] = 0
    if not isinstance(base["spawned_total"], int) or isinstance(base["spawned_total"], bool):
        base["spawned_total"] = 0
    return base


def load_state(path: Path, name_with_owner: str) -> dict[str, object]:
    if not path.is_file():
        return empty_state(name_with_owner)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty_state(name_with_owner)
    return _normalize_state(raw, name_with_owner)


def save_state(path: Path, state: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    history = state.get("spawn_history")
    if isinstance(history, list) and len(history) > MAX_SPAWN_HISTORY:
        state["spawn_history"] = history[-MAX_SPAWN_HISTORY:]
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def state_lock(path: Path) -> Iterator[None]:
    """Serialize read-modify-write access to the state file."""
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

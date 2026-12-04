#!/usr/bin/env python3
"""Shared helpers for run-monitor scripts: durations, JSON output and the state store."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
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
MAX_SEEN_RUNS = 2000
MAX_HISTORY = 200
MAX_CONSECUTIVE_ERRORS = 5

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


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload))
    sys.exit(0)


def read_stdin_json() -> dict:
    raw = sys.stdin.read().strip()
    value = json.loads(raw) if raw else {}
    if not isinstance(value, dict):
        raise ValueError("stdin must be a JSON object.")
    return value


def default_log_dir() -> Path:
    return Path(tempfile.gettempdir()) / "conductor"


def default_state_path() -> Path:
    return Path.home() / ".conductor" / "run-monitor" / "state.json"


def empty_state() -> dict:
    return {
        "version": STATE_VERSION,
        "initialized_at": "",
        "session_polls": 0,
        "last_poll_session_id": "",
        "last_poll_at": "",
        "consecutive_errors": 0,
        # Event-log file name -> {"finished": bool, "flagged": [occurrence keys], "seen_at": iso}
        "runs": {},
        # Fingerprint -> signature record (status, counts, occurrences, outcome)
        "signatures": {},
        # Fingerprints waiting for analysis, oldest first
        "queue": [],
        # "workflow::step" -> recent agent costs in USD
        "baselines": {},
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


SUPERVISOR_STATE = Path.home() / ".conductor" / "supervisor-monitor" / "state.json"


def supervisor_state(path: Path | None = None) -> dict:
    """The supervisor-monitor's state (read only), or {} where there is none."""
    try:
        data = json.loads((path or SUPERVISOR_STATE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_private(path: Path, text: str) -> None:
    """Atomically write a file readable only by the current user."""
    path.parent.mkdir(parents=True, exist_ok=True)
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
    runs = state["runs"]
    if len(runs) > MAX_SEEN_RUNS:
        oldest = sorted(runs, key=lambda k: str(runs[k].get("seen_at", "")))
        for key in oldest[: len(runs) - MAX_SEEN_RUNS]:
            runs.pop(key, None)
    state["history"] = state["history"][-MAX_HISTORY:]
    write_private(path, json.dumps(state, indent=2, sort_keys=True) + "\n")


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


def case_dir(state_path: Path, fingerprint: str) -> Path:
    return state_path.parent / "cases" / fingerprint


def pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def run_alive(run_id: str) -> bool:
    """Is this background run still in Conductor's run registry with a live process?"""
    if not run_id:
        return False
    try:
        record = json.loads((Path.home() / ".conductor" / "runs" / f"{run_id}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(record, dict) and pid_alive(record.get("pid"))


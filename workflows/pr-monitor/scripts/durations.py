#!/usr/bin/env python3
"""Parse and format human-readable duration strings (e.g. '5m', '1h', '1h30m', '90s')."""

from __future__ import annotations

import re

_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}

_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)([smhd])", re.IGNORECASE)
MAX_WAIT_SECONDS = 86400  # Conductor wait step 24h cap


def parse_duration_seconds(value: object, *, allow_zero: bool = True, max_seconds: int | None = None) -> int:
    """Parse a duration string or non-negative number into whole seconds."""
    if isinstance(value, bool):
        raise ValueError(f"Duration must be a string or number, not boolean: {value!r}")

    seconds: float
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("Duration cannot be empty.")
        try:
            seconds = float(text)
        except ValueError:
            pos = 0
            total = 0.0
            for match in _TOKEN_RE.finditer(text):
                if match.start() != pos:
                    raise ValueError(f"Invalid duration syntax: {value!r}")
                amount = float(match.group(1))
                unit = match.group(2).lower()
                total += amount * _UNIT_SECONDS[unit]
                pos = match.end()
            if pos != len(text) or pos == 0:
                raise ValueError(f"Invalid duration syntax: {value!r}")
            seconds = total
    else:
        raise ValueError(f"Unsupported duration value: {value!r}")

    if seconds < 0:
        raise ValueError(f"Duration cannot be negative: {value!r}")
    whole = int(round(seconds))
    if not allow_zero and whole <= 0:
        raise ValueError(f"Duration must be greater than 0: {value!r}")
    if max_seconds is not None and whole > max_seconds:
        raise ValueError(f"Duration {value!r} ({whole}s) exceeds maximum allowed {max_seconds}s.")
    return whole


def format_duration(seconds: int) -> str:
    """Render seconds as a compact human-readable string like '1h 12m' or '45s'."""
    remaining = max(0, int(seconds))
    if remaining < 60:
        return f"{remaining}s"
    parts: list[str] = []
    hours, remaining = divmod(remaining, 3600)
    minutes, secs = divmod(remaining, 60)
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs and not hours:
        parts.append(f"{secs}s")
    return " ".join(parts) or "0s"

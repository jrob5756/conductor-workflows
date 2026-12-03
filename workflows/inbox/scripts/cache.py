#!/usr/bin/env python3
"""Best-effort bridge to the teams-cache plugin's CLI (`teams_cache.py`).

The monitor keeps the cache warm (chats, users and recent messages it
fetches anyway) and reads identity and channel-to-team mappings from it. The
cache is optional: when the CLI cannot be found, every call is a no-op.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

TIMEOUT = 20


def candidate_paths() -> list[Path]:
    """Places the teams plugin's CLI usually lives, most specific first."""
    paths: list[Path] = []
    env = os.environ.get("TEAMS_CACHE_SCRIPT", "").strip()
    if env:
        paths.append(Path(os.path.expanduser(env)))
    home = Path.home()
    settings = home / ".copilot" / "settings.json"
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    markets = data.get("extraKnownMarketplaces") if isinstance(data, dict) else None
    for market in (markets or {}).values():
        source = market.get("source") if isinstance(market, dict) else None
        if isinstance(source, dict) and source.get("source") == "directory" and source.get("path"):
            root = Path(os.path.expanduser(str(source["path"])))
            paths += [root / "plugins" / "teams" / "scripts" / "teams_cache.py",
                      root / "dist" / "copilot" / "teams" / "scripts" / "teams_cache.py"]
    for base in (home / ".copilot" / "installed-plugins", home / ".claude" / "plugins"):
        if base.is_dir():
            paths += sorted(base.glob("*/teams*/scripts/teams_cache.py"))
            paths += sorted(base.glob("*/*/teams*/scripts/teams_cache.py"))
    return paths


def find_script(override: str = "") -> str:
    """Resolve the cache CLI. `override` may be a path, or "off" to disable the cache."""
    value = override.strip()
    if value.lower() in {"off", "none", "false", "disabled"}:
        return ""
    if value:
        path = Path(os.path.expanduser(value))
        return str(path) if path.is_file() else ""
    for path in candidate_paths():
        if path.is_file():
            return str(path)
    return ""


class TeamsCache:
    def __init__(self, script: str):
        self.script = script
        self.errors = 0

    @property
    def enabled(self) -> bool:
        return bool(self.script)

    def _run(self, *args: str, stdin: str | None = None) -> object | None:
        if not self.script:
            return None
        try:
            proc = subprocess.run(
                [sys.executable, self.script, *args],
                input=stdin, capture_output=True, text=True, timeout=TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            self.errors += 1
            return None
        if proc.returncode == 1:  # not found
            return None
        if proc.returncode != 0:
            self.errors += 1
            return None
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            self.errors += 1
            return None

    def me(self) -> dict:
        found = self._run("lookup", "me")
        return found if isinstance(found, dict) and found.get("user_id") else {}

    def export(self) -> dict:
        found = self._run("export")
        return found if isinstance(found, dict) else {}

    def upsert_user(self, name: str, *, upn: str = "", user_id: str = "") -> None:
        if name and (upn or user_id):
            self._run("upsert", "user", name, f"--upn={upn}", f"--user-id={user_id}")

    def upsert_chat(self, label: str, chat_id: str, chat_type: str, members: list[str] | None = None) -> None:
        if not label or not chat_id:
            return
        args = ["upsert", "chat", label, f"--chat-id={chat_id}", f"--type={chat_type}"]
        if members:
            args.append(f"--members={json.dumps(sorted(set(members)))}")
        self._run(*args)

    def store_messages(self, label: str, messages: list[dict]) -> None:
        """Store fetched chat messages ({id, sender, content, timestamp, raw_html}) under a chat label."""
        if label and messages:
            self._run("messages", "store", label, "--stdin", stdin=json.dumps(messages))


def channel_team_map(export: dict) -> dict[str, str]:
    """channel id -> team id from a cache export."""
    teams = {row.get("team_name"): row.get("team_id") for row in export.get("teams") or [] if isinstance(row, dict)}
    mapping: dict[str, str] = {}
    for row in export.get("channels") or []:
        if isinstance(row, dict) and row.get("channel_id") and teams.get(row.get("team_name")):
            mapping[str(row["channel_id"])] = str(teams[row["team_name"]])
    for row in export.get("chats") or []:
        if isinstance(row, dict) and row.get("type") == "channel" and row.get("chat_id") and row.get("team_id"):
            mapping.setdefault(str(row["chat_id"]), str(row["team_id"]))
    return mapping

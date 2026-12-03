#!/usr/bin/env python3
"""Preflight for inbox-monitor: validate inputs, find tools and resolve the signed-in user."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import uuid

from cache import TeamsCache, find_script
from common import (
    MAX_WAIT_SECONDS,
    default_state_path,
    emit,
    parse_duration_seconds,
    parse_non_negative_int,
    read_stdin_json,
    requests_dir,
)
from mcp_client import AuthError, McpError, McpSession

FAILED = {
    "ok": False, "me": {}, "state_file": "", "session_id": "", "cache_script": "",
    "answer_workflow": "", "poll_interval_seconds": 0, "settle_seconds": 0, "cooldown_seconds": 0,
    "max_research_per_hour": 0, "max_concurrent_research": 0, "max_polls": 0, "summary": "",
}


def fail(message: str) -> None:
    emit({**FAILED, "error": message, "summary": message})


def resolve_answer_workflow(override: str, workflow_dir: str) -> str:
    if override.strip():
        return override.strip()
    sibling = Path(workflow_dir).resolve() / "answer.yaml" if workflow_dir else None
    return str(sibling) if sibling and sibling.is_file() else "inbox-answer"


def identity_from_details(details: object) -> dict:
    """Normalize m365-user GetMyDetails output (shape varies a little between versions)."""
    if isinstance(details, dict) and isinstance(details.get("value"), dict):
        details = details["value"]
    if isinstance(details, dict) and isinstance(details.get("user"), dict):
        details = details["user"]
    if not isinstance(details, dict):
        return {}
    upn = str(details.get("userPrincipalName") or details.get("mail") or details.get("upn") or "")
    return {
        "id": str(details.get("id") or details.get("userId") or ""),
        "name": str(details.get("displayName") or details.get("display_name") or ""),
        "upn": upn,
    }


def resolve_identity(cache: TeamsCache) -> dict:
    cached = cache.me() if cache.enabled else {}
    me = {
        "id": str(cached.get("user_id") or ""),
        "name": str(cached.get("display_name") or ""),
        "upn": str(cached.get("upn") or ""),
    }
    if not all(me.values()):
        with McpSession("m365-user") as session:
            found = identity_from_details(session.call("GetMyDetails", {}))
        me = {key: me[key] or found.get(key, "") for key in me}
    if not me["id"] or not me["name"]:
        raise McpError("Could not determine the signed-in user (id and display name).")
    me["domain"] = me["upn"].split("@", 1)[1].lower() if "@" in me["upn"] else ""
    return me


def main() -> None:
    import sys

    workflow_dir = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        cfg = read_stdin_json()
        poll_interval = parse_duration_seconds(cfg.get("poll_interval", "2m"), allow_zero=False,
                                               max_seconds=MAX_WAIT_SECONDS)
        settle = parse_duration_seconds(cfg.get("settle", "10m"))
        cooldown = parse_duration_seconds(cfg.get("cooldown", "2h"))
        per_hour = parse_non_negative_int(cfg.get("max_research_per_hour", 6), "max_research_per_hour")
        concurrent = parse_non_negative_int(cfg.get("max_concurrent_research", 2), "max_concurrent_research")
        max_polls = parse_non_negative_int(cfg.get("max_polls", 0), "max_polls")
        if not any(cfg.get(k, True) for k in ("include_direct", "include_mentions", "include_mail")):
            fail("Nothing to watch: include_direct, include_mentions and include_mail are all false.")

        for tool in ("agency", "conductor"):
            if not shutil.which(tool):
                fail(f"Could not find '{tool}' on PATH; inbox-monitor needs it.")

        cache = TeamsCache(find_script(str(cfg.get("teams_cache") or "")))
        me = resolve_identity(cache)

        override = str(cfg.get("state_file") or "").strip()
        state_path = Path(os.path.expanduser(override)).resolve() if override else default_state_path()
        if cfg.get("reset_state") and not cfg.get("dry_run"):
            state_path.unlink(missing_ok=True)
            shutil.rmtree(requests_dir(state_path), ignore_errors=True)

        summary = f"Watching as {me['name']}; cache {'on' if cache.enabled else 'off'}; state {state_path}."
        emit({
            "ok": True,
            "error": "",
            "me": me,
            "state_file": str(state_path),
            "session_id": uuid.uuid4().hex[:12],
            "cache_script": cache.script,
            "answer_workflow": resolve_answer_workflow(str(cfg.get("answer_workflow") or ""), workflow_dir),
            "poll_interval_seconds": poll_interval,
            "settle_seconds": settle,
            "cooldown_seconds": cooldown,
            "max_research_per_hour": per_hour,
            "max_concurrent_research": concurrent,
            "max_polls": max_polls,
            "summary": summary,
        })
    except AuthError as exc:
        fail(f"Microsoft 365 sign-in failed: {exc}. Run `agency mcp teams` once interactively to sign in.")
    except (McpError, OSError, ValueError) as exc:
        fail(f"inbox-monitor preflight failed: {exc}")


if __name__ == "__main__":
    main()

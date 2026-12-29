#!/usr/bin/env python3
"""Decide, from cheap metadata, whether a first-pass review may skip the concept review.

Two steps around the workflow's `classify_pr` decision step:

`pr_kind.py facts WORKTREE BASE_SHA HEAD_SHA` (the `pr_facts` step) reads
{"title", "body"} on stdin and prints {"ok", "error", "context"}: the title, a
capped description, the changed paths with their +/- counts and a small diff
excerpt, all from the local worktree, so no GitHub call is made.

`pr_kind.py verdict` (the `concept_skip` step) reads {"decision", "model"} on
stdin and prints {"skip", "kind", "probability", "user_facing", "model",
"note", "reason"}. It skips only when the decision model is confident the
change is mechanical (docs, tests, a dependency bump, CI/build or a pure
refactor) AND confident nobody using the project will notice it. Anything
else, including any failure, keeps the concept review.
"""

from __future__ import annotations

import json
from pathlib import PurePosixPath
import subprocess
import sys

SKIPPABLE = ("docs_only", "tests_only", "dependency_bump", "ci_or_build", "refactor")
CONFIDENT = 0.85
USER_FACING_MAX = 0.15

BODY_CHARS = 3000
MAX_FILES = 150
FILE_EXCERPT_CHARS = 1500
EXCERPT_CHARS = 12000
GIT_TIMEOUT = 60
# Changed and counted, but their contents say nothing about intent.
GENERATED = {
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
    "uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock", "Cargo.lock", "go.sum",
    "Gemfile.lock", "composer.lock", "packages.lock.json",
}


def emit(payload: dict) -> None:
    print(json.dumps(payload))


def clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "\n…[truncated]"


def numstat(worktree: str, base: str, head: str, *, incremental: bool = False, renames: bool = True) -> list[dict]:
    revision = f"{base}..{head}" if incremental else f"{base}...{head}"
    out = subprocess.run(
        ["git", "-C", worktree, "diff", "--numstat", "-z", "--no-color", "--no-ext-diff", "--no-textconv",
         "-M" if renames else "--no-renames", revision, "--"],
        capture_output=True, text=True, timeout=GIT_TIMEOUT, check=True,
    ).stdout
    tokens = out.split("\0")
    files, i = [], 0
    while i < len(tokens):
        record = tokens[i]
        i += 1
        if not record:
            continue
        added, deleted, path = record.split("\t", 2)
        entry: dict = {}
        if not path:  # a rename: the two paths follow as separate tokens
            entry["renamed_from"], path = tokens[i], tokens[i + 1]
            i += 2
        binary = added == "-"
        files.append({
            "path": path,
            **entry,
            "added": None if binary else int(added),
            "deleted": None if binary else int(deleted),
        })
    return files


def excerpt_from(lines) -> str:
    """The start of each file's diff, skipping lock files, cut at EXCERPT_CHARS overall."""
    parts: list[str] = []
    total, current, skip = 0, 0, False
    for line in lines:
        if line.startswith("diff --git "):
            name = PurePosixPath(line.rstrip("\n").rsplit(" b/", 1)[-1]).name
            skip, current = name in GENERATED, 0
            if skip:
                parts.append(line.replace("diff --git", "diff (lock file, contents omitted)", 1))
                continue
        if skip or current >= FILE_EXCERPT_CHARS:
            continue
        piece = line[: FILE_EXCERPT_CHARS - current]
        if total + len(piece) > EXCERPT_CHARS:
            parts.append("…[diff excerpt truncated]\n")
            break
        parts.append(piece)
        current += len(piece)
        total += len(piece)
    return "".join(parts)


def diff_excerpt(worktree: str, base: str, head: str) -> str:
    with subprocess.Popen(
        ["git", "-C", worktree, "diff", "--no-color", "--no-ext-diff", "-M", "-U1", f"{base}...{head}"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
    ) as proc:
        try:
            return excerpt_from(proc.stdout)
        finally:
            proc.kill()  # the excerpt may stop long before git does


def facts(argv: list[str], stdin: str) -> dict:
    if len(argv) != 3:
        return {"ok": False, "error": "Expected worktree, base sha and head sha.", "context": {}}
    worktree, base, head = argv
    try:
        meta = json.loads(stdin or "{}")
        files = numstat(worktree, base, head)
        excerpt = diff_excerpt(worktree, base, head)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"Could not read the change: {exc}", "context": {}}
    if not files:
        return {"ok": False, "error": "The pull request changes no files.", "context": {}}
    counted = [f for f in files if f["added"] is not None]
    context = {
        "title": str(meta.get("title") or ""),
        "description": clip(str(meta.get("body") or ""), BODY_CHARS),
        "files_changed": len(files),
        "lines_added": sum(f["added"] for f in counted),
        "lines_deleted": sum(f["deleted"] for f in counted),
        "files": files[:MAX_FILES],
        "diff_excerpt": excerpt,
    }
    if len(files) > MAX_FILES:
        context["files_not_listed"] = len(files) - MAX_FILES
    return {"ok": True, "error": "", "context": context}


def probability(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0.0 <= number <= 1.0 else None


def verdict_from(decision: dict | None, model: str) -> dict:
    decision = decision or {}
    result = {
        "skip": False, "kind": "", "probability": 0.0, "user_facing": None,
        "model": str(decision.get("model") or model or ""), "note": "", "reason": "",
    }
    if not decision.get("ok"):
        result["reason"] = f"Decision model gave no answer ({decision.get('error_kind') or 'not run'})."
        return result
    kind = decision.get("kind") or {}
    value = kind.get("value") if isinstance(kind, dict) else None
    probabilities = kind.get("probabilities") if isinstance(kind, dict) else None
    p_kind = probability((probabilities or {}).get(value)) if isinstance(probabilities, dict) else None
    facing = decision.get("user_facing") or {}
    p_facing = probability(facing.get("probability")) if isinstance(facing, dict) else None
    result.update(kind=str(value or ""), probability=p_kind or 0.0, user_facing=p_facing)
    label = f"{value} ({round((p_kind or 0) * 100)}%"
    label += f", user-facing {round(p_facing * 100)}%)" if p_facing is not None else ")"
    if value not in SKIPPABLE:
        result["reason"] = f"Concept review needed: {label}."
    elif p_kind is None or p_kind < CONFIDENT:
        result["reason"] = f"Concept review kept: decision model unsure, {label}."
    elif p_facing is None or p_facing > USER_FACING_MAX:
        result["reason"] = f"Concept review kept: may be user-facing, {label}."
    else:
        result["skip"] = True
        result["note"] = (
            f"Concept review skipped: {value} (decision model, {round(p_kind * 100)}%; "
            f"user-facing {round(p_facing * 100)}%)."
        )
        result["reason"] = result["note"]
    return result


def main(argv: list[str]) -> None:
    command = argv[0] if argv else ""
    stdin = sys.stdin.read()
    if command == "facts":
        emit(facts(argv[1:], stdin))
    elif command == "verdict":
        try:
            payload = json.loads(stdin or "{}")
        except ValueError:
            payload = {}
        emit(verdict_from(payload.get("decision"), str(payload.get("model") or "")))
    else:
        emit({"ok": False, "error": "Usage: pr_kind.py facts|verdict", "context": {}})


if __name__ == "__main__":
    main(sys.argv[1:])

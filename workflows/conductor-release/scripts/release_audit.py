"""Prepare a pinned release audit and replay only validated changelog edits."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from release import (
    GIT_AUTH, NAME_WITH_OWNER, UV_ENV_DROP, ReleaseError, changed_paths, fragment_names,
    gh_json, must, pin_identity, set_lock_version, set_project_version,
)

FRAGMENT = re.compile(r"(?:[0-9]+|\+[a-zA-Z0-9_-]+)\.(added|changed|fixed|removed)(?:\.[0-9]+)?\.md")
HERE = Path(__file__).resolve().parent


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def preflight(st: dict, dry_run: bool) -> None:
    """Exercise the actual build tools without consuming fragments or modifying the lock."""
    wt = st["worktree_path"]
    old, new = st["current_version"], st["version"]
    set_project_version(Path(wt, "pyproject.toml").read_text(encoding="utf-8"), old, new)
    set_lock_version(Path(wt, "uv.lock").read_text(encoding="utf-8"), old, new)
    must(["uv", "lock", "--check", "--offline"], cwd=wt,
         env={k: v for k, v in os.environ.items() if k not in UV_ENV_DROP})
    must(["make", "changelog-draft", f"VERSION={new}"], cwd=wt)
    if not dry_run:
        pin_identity()
        for identity in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            must(["git", "var", identity], cwd=wt)
        must(["git", *GIT_AUTH, "push", "--dry-run", "--no-verify", "origin",
              f"HEAD:refs/heads/{st['branch']}"], cwd=wt, timeout=60)
    remote = must(["git", "ls-remote", "origin", "refs/heads/main",
                   f"refs/heads/{st['branch']}", f"refs/tags/{st['tag']}"], cwd=wt)
    if remote.split() != [st["base_sha"], "refs/heads/main"]:
        raise ReleaseError("Remote main, release branch or tag changed during preparation. Re-run from fresh state.")


def fragments(st: dict) -> dict[str, str]:
    wt = st["worktree_path"]
    if must(["git", "rev-parse", "HEAD"], cwd=wt) != st["base_sha"] or changed_paths(wt):
        raise ReleaseError("Expected a clean release worktree at the audited main commit.")
    folder = Path(wt, "changelog.d")
    if folder.is_symlink() or fragment_names(os.listdir(folder)) != sorted(st["fragments"]):
        raise ReleaseError("Unexpected changelog.d contents.")
    result = {}
    for name in st["fragments"]:
        path = folder / name
        if not FRAGMENT.fullmatch(name) or path.is_symlink() or not path.is_file():
            raise ReleaseError(f"Invalid changelog fragment: {name}")
        result[name] = path.read_bytes().decode("utf-8")
    return result


def diff_evidence(diff: str) -> tuple[str, bool]:
    """Spread the budget across files so the first large file cannot hide another fix."""
    if len(diff) <= 16000:
        return diff, False
    parts = re.split(r"(?m)^diff --git ", diff)[1:]
    budget = 16000 // max(1, len(parts))
    excerpts = []
    for part in parts:
        lines = part.splitlines()
        additions = [s for s in lines if s.startswith("+") and not s.startswith("+++")]
        changes = [s for s in lines if s.startswith(("@@", "-")) and not s.startswith("---")]
        excerpts.append("\n".join([lines[0], *additions, *changes])[:budget])
    return "\n".join(excerpts), True


def commit_evidence(wt: str, commit: dict) -> dict:
    sha, number = commit["sha"], commit["pr"]
    show = ["git", "show", "--no-ext-diff", "--no-textconv", "--format=", sha]
    files = must([*show, "--stat=100,70,50"], cwd=wt)
    diff = must([*show, "--unified=0", "--", "src", "pyproject.toml",
                 ":(exclude)src/conductor/web/static"], cwd=wt)
    excerpt, truncated = diff_evidence(diff)
    row = {**commit, "files": files, "diff_excerpt": excerpt, "diff_truncated": truncated}
    if number:
        pr = gh_json(["pr", "view", str(number), "-R", NAME_WITH_OWNER, "--json",
                      "number,title,body,mergeCommit,closingIssuesReferences"])
        if not isinstance(pr, dict) or pr.get("number") != number or (pr.get("mergeCommit") or {}).get("oid") != sha:
            raise ReleaseError(f"PR #{number} does not match commit {sha}.")
        row.update(title=pr["title"], description=(pr.get("body") or "")[:2400],
                   issues=[i["number"] for i in pr.get("closingIssuesReferences") or []],
                   pr_digest=digest(pr))
    return row


def evidence(st: dict, original: dict) -> dict:
    wt = st["worktree_path"]
    return {"previous_tag": st["last_tag"], "base_sha": st["base_sha"], "version": st["version"],
            "commits": [commit_evidence(wt, c) for c in st["commits"]], "fragments": original,
            "contract": Path(wt, "changelog.d", "README.md").read_text(encoding="utf-8")}


def cache_path(st: dict, dry_run: bool) -> Path:
    common = must(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=st["worktree_path"])
    return Path(common, "conductor-release-preview.json" if dry_run else "conductor-release-audit.json")


def cache_key(packet: dict) -> str:
    # Includes provider, model, effort, prompts, output contract and evidence/validation logic.
    return digest([packet, (HERE.parent / "workflow.yaml").read_text(encoding="utf-8"),
                   Path(__file__).read_text(encoding="utf-8")])


def validate(packet: dict, proposal: dict) -> dict:
    """Validate the whole proposal before touching the first file, including on replay."""
    if not isinstance(proposal, dict) or not all(isinstance(proposal.get(k), list)
                                                for k in ("entries", "edits", "notes")):
        raise ReleaseError("Missing release audit entries, edits or notes.")
    if not all(isinstance(note, str) for note in proposal["notes"]):
        raise ReleaseError("Invalid audit notes.")
    commits, entries = packet["commits"], proposal["entries"]
    if len(entries) != len(commits):
        raise ReleaseError("Release audit must cover every commit exactly once.")
    original = packet["fragments"]
    numbers = {str(n) for c in commits for n in [c["pr"], *c.get("issues", [])] if n}
    writes, removed = set(), set()
    for edit in proposal["edits"]:
        if not isinstance(edit, dict) or not all(isinstance(edit.get(k), str) for k in ("name", "previous", "text")):
            raise ReleaseError("Invalid fragment edit.")
        name, old, body = edit["name"], edit["previous"], edit["text"].strip()
        if not FRAGMENT.fullmatch(name) or name in writes or name in removed or not body or "\0" in body:
            raise ReleaseError(f"Invalid or duplicate fragment edit: {name!r}")
        if name not in original and not name.startswith("+") and name.split(".")[0] not in numbers:
            raise ReleaseError(f"Unverified issue or PR number in {name}.")
        if old:
            if old not in original or not old.startswith("+") or old in writes or old in removed \
                    or name in original or name.startswith("+"):
                raise ReleaseError(f"Invalid fragment rename: {old!r} to {name!r}")
            removed.add(old)
        writes.add(name)
    final = (original.keys() - removed) | writes
    table = ["| Commit | PR | Disposition |", "| --- | --- | --- |"]
    covered = set()
    for c, entry in zip(commits, entries):
        if not isinstance(entry, dict) or entry.get("commit") != c["short"]:
            raise ReleaseError(f"Expected audit entry for {c['short']} in commit order.")
        category, names, reason = entry.get("category"), entry.get("fragments"), entry.get("reason")
        if category not in ("Added", "Changed", "Fixed", "Removed", "Internal") \
                or not isinstance(reason, str) or not reason.strip() or not isinstance(names, list) \
                or not all(isinstance(n, str) and n in final for n in names) \
                or bool(names) != (category != "Internal"):
            raise ReleaseError(f"Invalid disposition or fragment coverage for {c['short']}.")
        covered.update(names)
        detail = ", ".join(f"`{n}`" for n in names) or " ".join(reason.split()).replace("|", r"\|")
        pr = f"#{c['pr']}" if c["pr"] else "-"
        table.append(f"| `{c['short']}` | {pr} | {category}: {detail} |")
    if not final or not writes <= covered:
        raise ReleaseError("Empty release or edits not accounted for in the audit.")
    return {"audit": "\n".join(table), "notes": list(proposal["notes"]),
            "fragments_added": sorted(writes - original.keys()),
            "fragments_corrected": sorted(writes & original.keys())}


def read_cache(path: Path, key: str, packet: dict) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        proposal = record["proposal"]
        if record["key"] == key and record["checksum"] == digest([key, proposal]):
            validate(packet, proposal)
            return proposal
    except (OSError, ValueError, TypeError, KeyError, ReleaseError):
        pass  # Absent, incomplete and obsolete entries are all cache misses.
    return None


def save_cache(path: Path, key: str, proposal: dict) -> None:
    record = {"key": key, "proposal": proposal, "checksum": digest([key, proposal])}
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".release-audit-")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def prepare(st: dict, dry_run: bool) -> dict:
    preflight(st, dry_run)
    packet = evidence(st, fragments(st))
    key = cache_key(packet)
    cached = read_cache(cache_path(st, dry_run), key, packet)
    return {"evidence": packet, "key": key, "cached": cached, "cache_hit": cached is not None}


def apply(st: dict, dry_run: bool, packet: dict, key: str, proposal: dict, cache_hit: bool) -> dict:
    if key != cache_key(packet) or packet["base_sha"] != st["base_sha"] or packet["version"] != st["version"] \
            or packet["previous_tag"] != st["last_tag"] or packet["fragments"] != fragments(st):
        raise ReleaseError("Audit inputs changed; restart the release.")
    summary = validate(packet, proposal)
    folder = Path(st["worktree_path"], "changelog.d")
    for edit in proposal["edits"]:
        dest = folder / edit["name"]
        mode = "w" if edit["name"] in packet["fragments"] else "x"
        with dest.open(mode, encoding="utf-8") as f:
            f.write(edit["text"].strip() + "\n")
        if edit["previous"]:
            (folder / edit["previous"]).unlink()
    if not cache_hit:
        try:
            save_cache(cache_path(st, dry_run), key, proposal)
        except OSError:
            summary["notes"].append("Could not save the release audit; a retry will audit again.")
    return {**summary, "cache_hit": cache_hit}


def main(command: str, data: dict) -> dict:
    try:
        if command == "prepare":
            result = prepare(data["state"], data["dry_run"])
        elif command == "apply":
            result = apply(data["state"], data["dry_run"], data["evidence"], data["key"],
                           data["proposal"], data["cache_hit"])
        else:
            raise ReleaseError(f"Unknown audit step: {command}")
    except (ReleaseError, OSError, KeyError, ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "error": "", **result}


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1], json.load(sys.stdin))))

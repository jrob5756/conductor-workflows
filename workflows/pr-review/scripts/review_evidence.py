"""Prepare bounded, pinned evidence and choose a reviewer, never a verdict."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from pr_kind import GIT_TIMEOUT, clip, numstat

ASTRA = "gpt-6.3-astra"
SOL = "gpt-6.2-sol"
MAX_PACKET = 76000


def reviewer(files: list[dict], prior: dict | None) -> tuple[str, str]:
    if not files or any(f["added"] is None for f in files):
        return ASTRA, "no comparable text or binary changes"
    if len(files) > 12 or sum(f["added"] + f["deleted"] for f in files) > 800:
        return ASTRA, "large change"
    if prior is not None:
        items = prior["prior_items"]
        if not prior.get("last_review_commit") or prior.get("items_dropped") or prior.get("thread_error"):
            return ASTRA, "incomplete review history"
        if not items or len(items) > 4 or any(i.get("source_type") not in ("ci", "code") for i in items):
            return ASTRA, "complex or legacy feedback"
    return SOL, "routine change"


def git_text(worktree: str, *args: str, limit: int = 2_000_000) -> str:
    """Read only a prefix even for a huge patch or blob. Never follow worktree symlinks."""
    with subprocess.Popen(["git", "-C", worktree, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            data = proc.stdout.read(limit + 1)
            if len(data) > limit:
                return data[:limit].decode(errors="replace") + "\n…[truncated]"
            if proc.wait(timeout=GIT_TIMEOUT):
                raise ValueError("git could not read pinned evidence")
            return data.decode(errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()


def linked_issues(repository: str, body: str) -> str:
    """Only read same-repository references with the identity pinned by github_auth.py."""
    host = os.environ["PR_REVIEW_GH_HOST"]
    pattern = rf"(?<![\w/])#(\d+)\b|https://{re.escape(host)}/{re.escape(repository)}/issues/(\d+)\b"
    numbers = dict.fromkeys(a or b for a, b in re.findall(pattern, body, re.I))
    refs = []
    for number in list(numbers)[:4]:
        try:
            result = subprocess.run(
                ["gh", "api", f"repos/{repository}/issues/{number}", "--jq", "{title,body}"],
                capture_output=True, text=True, check=True, timeout=10,
            )
            refs.append(f"#{number}: {clip(result.stdout, 2500)}")
        except (OSError, subprocess.SubprocessError):
            refs.append(f"#{number}: unavailable; check directly if needed")
    if len(numbers) > 4:
        refs.append("Additional references omitted.")
    return "\n".join(refs)


def concept_context(worktree: str, head: str, patches: list[str]) -> list[str]:
    parts = []
    for path, limit in (("README.md", 4500), ("CONTRIBUTING.md", 1700), ("AGENTS.md", 2200)):
        try:
            text = git_text(worktree, "cat-file", "blob", f"{head}:{path}", limit=limit)
        except ValueError:
            continue  # Repositories need not have all three documents.
        parts.append(f"{path}\n{text}")
    docs, other = [], []
    for patch in patches:
        header = patch.partition("\n")[0]
        if header.endswith(".md"):
            docs.append(patch)
        elif not header.endswith(".lock"):
            other.append(patch)
    selected = docs[:3] + sorted(other, key=lambda p: "tests/" in p.partition("\n")[0])
    parts.append("Representative PR patch:\n" + clip("\n".join(clip(p, 1700) for p in selected), 9500))
    return parts


def followup_context(worktree: str, head: str, patches: list[str], items: list[dict]) -> list[str]:
    targets: dict[str, set[int]] = {}
    for item in items:
        if item.get("source_type") != "ci" and item.get("path"):
            targets.setdefault(item["path"], set()).add(int(item.get("line") or 1))
    patches.sort(key=lambda p: not any(p.partition("\n")[0].endswith(" b/" + path) for path in targets))
    parts = [clip("\n".join(clip(p, 16000) for p in patches), 34000) or "No changes since the reviewed commit."]
    for path, centers in targets.items():
        if sum(map(len, parts)) >= MAX_PACKET:
            parts.append("Additional files omitted; inspect them directly.")
            break
        patch = next((p for p in patches if p.partition("\n")[0].endswith(" b/" + path)), "")
        hunks = [(int(a), int(b)) for a, b in re.findall(r"(?m)^@@ -(\d+)(?:,\d+)? \+(\d+)", patch)]
        # Old line numbers can move. Include both the original and estimated current neighborhoods.
        for n in list(centers):
            delta = [new - old for old, new in hunks if old <= n]
            if delta:
                centers.add(max(1, n + delta[-1]))
        try:
            lines = git_text(worktree, "cat-file", "blob", f"{head}:{path}").splitlines()
        except ValueError:
            parts.append(f"{path}: unavailable at the reviewed head; check for moves.")
            continue
        indices = {i for n in centers for i in range(max(1, n - 28), min(len(lines), n + 28) + 1)}
        excerpt = "\n".join(f"{i}: {lines[i-1][:300]}" for i in sorted(indices))
        parts.append(clip(f"{path} (HEAD)\n{excerpt}", 8500))
    return parts


def prepare(data: dict) -> dict:
    worktree, base, head = data["worktree"], data["base"], data["head"]
    prior = data.get("prior")
    previous = prior.get("last_review_commit") if prior is not None else ""
    if not all(re.fullmatch(r"[0-9a-f]{40,64}", sha) for sha in (base, head, previous or base)):
        raise ValueError("invalid commit")
    files = numstat(worktree, previous or base, head, incremental=bool(previous), renames=False)
    model, reason = reviewer(files, prior)
    revision = f"{previous}..{head}" if previous else f"{base}...{head}"
    diff = git_text(worktree, "diff", "--no-ext-diff", "--no-textconv", "-U5", revision, "--")
    patches = [p for p in re.split(r"(?m)(?=^diff --git )", diff) if p.strip()]
    body = data.get("body") or ""
    if prior is None:
        body += "\nLinked issues:\n" + linked_issues(data["repository"], body)
        context = concept_context(worktree, head, patches)
    else:
        context = followup_context(worktree, head, patches, prior["prior_items"])
    paths = clip("\n".join(f["path"] for f in files), 3500)
    scope = "Since previous review" if previous else "Full PR"
    packet = "\n\n".join([clip(body, 6500), f"{scope} ({revision}), changed paths:\n{paths}", *context])
    return {"model": model, "reason": reason, "packet": clip(packet, MAX_PACKET)}


def main() -> None:
    try:
        result = prepare(json.load(sys.stdin))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        result = {"model": ASTRA, "reason": "evidence unavailable",
                  "packet": "Could not prepare pinned evidence. Inspect the full PR and current files directly."}
    print(json.dumps(result))


if __name__ == "__main__":
    main()

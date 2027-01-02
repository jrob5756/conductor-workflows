#!/usr/bin/env python3
"""Deterministic steps of the conductor-release workflow.

Usage:
    release.py state  <repo> <version> <force>
    release.py prepare <state_json>
    release.py build   <state_json>
    release.py open-pr <state_json> <audit_json>
    release.py merge-tag <state_json> <pr_number> <head_sha>
    release.py verify  <state_json>
    release.py discard <state_json>

Every subcommand prints one JSON object and exits 0; the workflow routes on its
fields. `ok` false always carries the reason in `error`.

The release contract is microsoft/conductor's own (docs/release-checklist.md,
changelog.d/README.md): pyproject.toml is the only hand-edited version, uv.lock
is regenerated, towncrier compiles changelog.d/ into CHANGELOG.md, and pushing
a `vX.Y.Z` tag on the merged release commit triggers .github/workflows/release.yml,
which creates the GitHub Release. Nothing here creates a release directly.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent / "pr_review"))

import github_auth  # noqa: E402  (copy of ship/scripts/pr_review/github_auth.py)
from merge_readiness import is_transient  # noqa: E402

NAME_WITH_OWNER = "microsoft/conductor"
HOST = "github.com"
# Pushes use gh's credential for the pinned identity, never an ambient helper or
# the account named in origin's URL (gh refuses it while another one is active).
GIT_AUTH = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
ORIGIN = re.compile(r"github\.com[:/]microsoft/conductor(\.git)?/?$", re.IGNORECASE)
VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
PR_REF = re.compile(r"\(#(\d+)\)\s*$")
RELEASE_FILES = {"CHANGELOG.md", "pyproject.toml", "uv.lock"}
MARKER = "<!-- towncrier release notes start -->"
# uv relocks against whatever index the shell points at; the lock must keep
# the sources it already records, so the version bump resolves offline from
# the lock alone.
UV_ENV_DROP = ("UV_INDEX_URL", "UV_DEFAULT_INDEX", "UV_EXTRA_INDEX_URL", "UV_FROZEN", "UV_LOCKED")
EXPECTED_ASSETS = ("constraints.txt", "constraints.txt.sha256")
FAILED_CONCLUSIONS = {"failure", "cancelled", "timed_out"}
RUN_APPEAR_SECONDS = 300
RUN_FINISH_SECONDS = 2700
POLL_SECONDS = 15


def run(args: list[str], cwd: str | None = None, env: dict | None = None,
        timeout: int = 300) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, cwd=cwd, env=env,  # noqa: S603
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", f"{args[0]} could not complete: {exc}"
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


class ReleaseError(Exception):
    pass


def must(args: list[str], cwd: str | None = None, **kwargs) -> str:
    rc, out, err = run(args, cwd=cwd, **kwargs)
    if rc != 0:
        raise ReleaseError(f"`{' '.join(args)}` failed: {err or out or f'exit {rc}'}")
    return out


def pin_identity() -> str:
    """Run this process's gh and git calls as a stored account with write access.

    The global gh account can be switched at any time (to one without access to
    microsoft/conductor); pinning GH_TOKEN keeps every write on the same identity.
    """
    try:
        identity, _ = github_auth.select_account(HOST, NAME_WITH_OWNER)
        env = github_auth.account_environment(HOST, identity["gh_user"], identity["auth_source"])
    except github_auth.AuthError as exc:
        raise ReleaseError(str(exc)) from exc
    os.environ.update(env)
    return identity["gh_user"]


def gh_json(args: list[str]) -> object:
    out = must(["gh", *args])
    try:
        return json.loads(out or "null")
    except json.JSONDecodeError as exc:
        raise ReleaseError(f"gh {' '.join(args[:2])} returned invalid JSON: {exc}") from exc


# --------------------------------------------------------------------------
# Pure helpers (unit tested)
# --------------------------------------------------------------------------

def parse_version(text: str) -> tuple[int, int, int] | None:
    match = VERSION.match(text.strip())
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def next_patch(current: str) -> str:
    parsed = parse_version(current)
    if parsed is None:
        raise ReleaseError(f"Current version {current!r} is not X.Y.Z.")
    return f"{parsed[0]}.{parsed[1]}.{parsed[2] + 1}"


def choose_version(current: str, requested: str) -> str:
    """The requested version, validated, or the next patch."""
    requested = requested.strip().removeprefix("v")
    if not requested:
        return next_patch(current)
    parsed, base = parse_version(requested), parse_version(current)
    if parsed is None:
        raise ReleaseError(f"Requested version {requested!r} is not X.Y.Z (pre-releases are not supported).")
    if base is None or parsed <= base:
        raise ReleaseError(f"Requested version {requested} is not greater than the current {current}.")
    return requested


def highest_tag(tags: list[str]) -> str:
    versions = [(tuple(int(p) for p in m.groups()), tag) for tag in tags if (m := TAG.match(tag))]
    return max(versions)[1] if versions else ""


def latest_published(releases: list[dict]) -> str:
    """Tag of the most recently published non-draft release, pre-releases included."""
    published = [r for r in releases if not r.get("isDraft") and r.get("publishedAt") and r.get("tagName")]
    return max(published, key=lambda r: r["publishedAt"])["tagName"] if published else ""


def resolve_base_tag(last_tag: str, top: str, runs: list[dict]) -> tuple[str, str]:
    """Resolve the baseline tag when `top` on origin/main is ahead of `last_tag` (latest published release).

    If `top`'s latest Release workflow run already concluded in failure, the tag was pushed and
    never published; fix forward from `top` (e.g. cut the next patch) instead of blocking forever.
    Any in-progress run or unexplained mismatch still raises ReleaseError.
    """
    if top == last_tag:
        return last_tag, ""
    if not runs:
        raise ReleaseError(f"The highest tag on origin/main is {top}, but the latest published release is "
                           f"{last_tag}. A release may be half-published; finish or clean it up by hand.")
    latest = runs[0]
    status = str(latest.get("status") or "")
    conclusion = str(latest.get("conclusion") or "")
    url = str(latest.get("url") or "")
    if status != "completed":
        raise ReleaseError(f"The Release workflow for {top} is still {status or 'running'}"
                           + (f": {url}" if url else "") + "; wait for it to finish.")
    if conclusion in FAILED_CONCLUSIONS:
        return top, (f"Previous tag {top} never published (Release workflow concluded {conclusion}"
                     + (f": {url}" if url else "") + "); fixing forward from it.")
    raise ReleaseError(f"The highest tag on origin/main is {top} (Release workflow concluded {conclusion or 'unknown'}), "
                       f"but the latest published release is {last_tag}. A release may be half-published; "
                       "finish or clean it up by hand.")


def fragment_names(paths: list[str]) -> list[str]:
    names = [Path(p).name for p in paths]
    return sorted(n for n in names if n != "README.md" and not n.startswith("."))


def project_version(pyproject: str) -> str:
    section = re.search(r"^\[project\]\s*$(.*?)(?=^\[|\Z)", pyproject, re.MULTILINE | re.DOTALL)
    match = section and re.search(r'^version\s*=\s*"([^"]+)"', section.group(1), re.MULTILINE)
    if not match:
        raise ReleaseError("pyproject.toml has no [project] version.")
    return match.group(1)


def set_project_version(pyproject: str, old: str, new: str) -> str:
    start = re.search(r"^\[project\]\s*$", pyproject, re.MULTILINE)
    if not start:
        raise ReleaseError("pyproject.toml has no [project] table.")
    head, tail = pyproject[: start.end()], pyproject[start.end():]
    updated, count = re.subn(rf'^version\s*=\s*"{re.escape(old)}"', f'version = "{new}"', tail,
                             count=1, flags=re.MULTILINE)
    if count != 1:
        raise ReleaseError(f'pyproject.toml [project] has no version = "{old}".')
    return head + updated


def set_lock_version(lock: str, old: str, new: str) -> str:
    """Bump conductor-cli's own entry in uv.lock, so `uv lock --offline` only has to
    confirm the lock instead of re-resolving from a uv cache that may be empty."""
    pattern = rf'^(\[\[package\]\]\nname = "conductor-cli"\nversion = )"{re.escape(old)}"$'
    updated, count = re.subn(pattern, rf'\g<1>"{new}"', lock, count=1, flags=re.MULTILINE)
    if count != 1:
        raise ReleaseError(f'uv.lock has no conductor-cli package at version "{old}".')
    return updated


def lock_diff_ok(diff: str, old: str, new: str) -> bool:
    """True when the only change to uv.lock is conductor-cli's version line."""
    changed = [line for line in diff.splitlines()
               if line[:1] in "+-" and not line.startswith(("+++", "---"))]
    return changed == [f'-version = "{old}"', f'+version = "{new}"']


def changelog_section(changelog: str, version: str) -> str:
    """The `## [version] - date` section's text, without the heading."""
    pattern = rf"^## \[{re.escape(version)}\] - .*?$\n(.*?)(?=^## \[|\Z)"
    match = re.search(pattern, changelog, re.MULTILINE | re.DOTALL)
    return match.group(1).strip() if match else ""


def section_count(changelog: str, version: str) -> int:
    return len(re.findall(rf"^## \[{re.escape(version)}\] - ", changelog, re.MULTILINE))


def parse_commits(log: str) -> list[dict]:
    commits = []
    for line in log.splitlines():
        sha, short, date, subject = (line.split("\t", 3) + ["", "", ""])[:4]
        if not sha:
            continue
        pr = PR_REF.search(subject)
        commits.append({"sha": sha, "short": short, "date": date, "subject": subject,
                        "pr": int(pr.group(1)) if pr else 0})
    return commits


def outside_release(paths: list[str]) -> list[str]:
    return sorted(p for p in paths if p not in RELEASE_FILES and not p.startswith("changelog.d/"))


def changed_paths(worktree: str) -> list[str]:
    """Tracked changes against HEAD (staged or not, deletions included) plus untracked files."""
    tracked = must(["git", "diff", "--name-only", "HEAD"], cwd=worktree).splitlines()
    untracked = must(["git", "ls-files", "--others", "--exclude-standard"], cwd=worktree).splitlines()
    return sorted({p for p in tracked + untracked if p})


def pr_body(state: dict, audit: dict, section: str) -> str:
    lines = [
        f"## Release {state['version']}",
        "",
        f"Previous release: `{state['last_tag']}`. Audited all **{len(state['commits'])}** commits in "
        f"`{state['last_tag']}..{state['base_sha'][:8]}`.",
    ]
    if state.get("fix_forward_note"):
        lines += ["", str(state["fix_forward_note"])]
    lines += [
        "",
        (audit.get("audit") or "").strip(),
        "",
        "### Changelog",
        "",
        section or "_(empty)_",
        "",
    ]
    notes = [n for n in (audit.get("notes") or []) if str(n).strip()]
    if notes:
        lines += ["### Notes", "", *[f"- {n}" for n in notes], ""]
    lines += [
        "### Validation",
        "",
        "- `make changelog-build` compiled every pending fragment; only `changelog.d/README.md` remains.",
        "- `uv lock --offline`: the only `uv.lock` change is the `conductor-cli` version.",
        "- `git diff --check` is clean, and the diff touches only CHANGELOG.md, changelog.d/, "
        "pyproject.toml and uv.lock.",
        "- Lint, type checks and tests run in this pull request's CI (Linux and Windows).",
        "",
        f"After this merges, the conductor-release workflow tags the merge commit `{state['tag']}`, "
        "which triggers the Release workflow.",
    ]
    return "\n".join(lines).strip() + "\n"


# --------------------------------------------------------------------------
# Subcommands
# --------------------------------------------------------------------------

def state(repo_arg: str, requested: str, force: str) -> dict:
    repo = os.path.abspath(os.path.expanduser(repo_arg or "."))
    root = must(["git", "rev-parse", "--show-toplevel"], cwd=repo)
    origin = must(["git", "remote", "get-url", "origin"], cwd=root)
    if not ORIGIN.search(origin):
        raise ReleaseError(f"{root}'s origin is {origin}, not github.com/{NAME_WITH_OWNER}.")
    must(["git", "fetch", "origin", "--prune", "--tags", "--force"], cwd=root)
    base_sha = must(["git", "rev-parse", "--verify", "origin/main^{commit}"], cwd=root)

    releases = gh_json(["release", "list", "-R", NAME_WITH_OWNER, "--limit", "30",
                        "--json", "tagName,isDraft,isPrerelease,publishedAt"])
    last_tag = latest_published(releases if isinstance(releases, list) else [])
    if not last_tag:
        raise ReleaseError("No published GitHub Release found.")
    rc, _, _ = run(["git", "merge-base", "--is-ancestor", last_tag, base_sha], cwd=root)
    if rc != 0:
        raise ReleaseError(f"The latest published release {last_tag} is not reachable from origin/main.")
    reachable = must(["git", "tag", "--merged", base_sha, "--list", "v*"], cwd=root).split()
    top = highest_tag(reachable)
    fix_forward_note = ""
    if top != last_tag:
        tag_runs = gh_json(["run", "list", "-R", NAME_WITH_OWNER, "--workflow", "release.yml", "--branch", top,
                            "--json", "databaseId,status,conclusion,url", "--limit", "5"])
        last_tag, fix_forward_note = resolve_base_tag(last_tag, top, tag_runs if isinstance(tag_runs, list) else [])

    current = project_version(must(["git", "show", f"{base_sha}:pyproject.toml"], cwd=root))
    if current != last_tag[1:]:
        raise ReleaseError(f"origin/main's pyproject.toml is {current}, but the latest release is {last_tag}. "
                           "A release may already be in progress (merged but not tagged).")
    if section_count(must(["git", "show", f"{base_sha}:CHANGELOG.md"], cwd=root), current) != 1:
        raise ReleaseError(f"origin/main's CHANGELOG.md has no single ## [{current}] section.")

    commits = parse_commits(must(["git", "log", "--reverse", "--format=%H%x09%h%x09%ad%x09%s",
                                  "--date=short", f"{last_tag}..{base_sha}"], cwd=root))
    fragments = fragment_names(must(["git", "ls-tree", "--name-only", base_sha, "changelog.d/"],
                                    cwd=root).splitlines())
    common = {"repo_root": root, "name_with_owner": NAME_WITH_OWNER, "base_sha": base_sha,
              "last_tag": last_tag, "current_version": current, "commits": commits,
              "fragments": fragments, "fix_forward_note": fix_forward_note}
    if not commits:
        return {**common, "nothing_to_release": True, "reason": f"No commits since {last_tag}."}
    if not fragments and force != "true":
        return {**common, "nothing_to_release": True,
                "reason": f"{len(commits)} commit(s) since {last_tag}, but no changelog fragments are pending."}

    open_prs = gh_json(["pr", "list", "-R", NAME_WITH_OWNER, "--state", "open", "--limit", "100",
                        "--json", "number,headRefName,url"])
    in_flight = [p for p in (open_prs or []) if str(p.get("headRefName", "")).startswith("chore/release-")]
    if in_flight:
        raise ReleaseError("A release pull request is already open: "
                           + ", ".join(p["url"] for p in in_flight) + ". Merge or close it first.")

    version = choose_version(current, requested)
    tag, branch = f"v{version}", f"chore/release-{version}"
    worktree = os.path.join(os.path.dirname(root), os.path.basename(root) + ".worktrees", f"release-{version}")
    if must(["git", "tag", "--list", tag], cwd=root):
        raise ReleaseError(f"Tag {tag} already exists locally.")
    if must(["git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}"], cwd=root):
        raise ReleaseError(f"Tag {tag} already exists on origin.")
    if run(["gh", "release", "view", tag, "-R", NAME_WITH_OWNER, "--json", "tagName"])[0] == 0:
        raise ReleaseError(f"GitHub Release {tag} already exists.")
    if must(["git", "ls-remote", "--heads", "origin", branch], cwd=root):
        raise ReleaseError(f"Branch {branch} already exists on origin; inspect it and delete it to retry.")
    # A local branch or worktree for this version without a pushed branch, PR
    # or tag is what a failed pass left behind; prepare() starts it over.
    return {**common, "nothing_to_release": False, "reason": "", "version": version, "tag": tag,
            "branch": branch, "worktree_path": worktree}


def discard_unpushed(st: dict) -> list[str]:
    """Drop the worktree and branch an earlier pass left before pushing anything.

    state() has checked that neither the branch, a release PR nor the tag
    reached origin, so they hold only release prep this pass regenerates. A
    path that is not a worktree of the repository is never deleted.
    """
    root, wt, branch, notes = st["repo_root"], st["worktree_path"], st["branch"], []
    if os.path.exists(wt):
        rc, _, err = run(["git", "worktree", "remove", "--force", wt], cwd=root)
        if rc != 0:
            raise ReleaseError(f"{wt} already exists and is not a removable worktree ({err}); "
                               "inspect it and remove it to retry.")
        notes.append(f"Discarded {wt} left by an earlier pass.")
    run(["git", "worktree", "prune"], cwd=root)
    if run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=root)[0] == 0:
        rc, _, err = run(["git", "branch", "-D", branch], cwd=root)
        if rc != 0:
            raise ReleaseError(f"Local branch {branch} already exists and could not be deleted ({err}); "
                               "inspect it and delete it to retry.")
        notes.append(f"Deleted unpushed branch {branch} left by an earlier pass.")
    return notes


def prepare(st: dict) -> dict:
    notes = discard_unpushed(st)
    os.makedirs(os.path.dirname(st["worktree_path"]), exist_ok=True)
    must(["git", "worktree", "add", st["worktree_path"], "-b", st["branch"], st["base_sha"]],
         cwd=st["repo_root"])
    return {"worktree_path": st["worktree_path"], "cleanup": notes}


def build(st: dict) -> dict:
    wt, old, new = st["worktree_path"], st["current_version"], st["version"]
    stray = outside_release(changed_paths(wt))
    if stray:
        raise ReleaseError("The audit changed files outside changelog.d/: " + ", ".join(stray))
    pending = fragment_names(os.listdir(os.path.join(wt, "changelog.d")))
    if not pending:
        raise ReleaseError("No changelog fragments to compile; the release would have empty notes.")

    must(["make", "changelog-build", f"VERSION={new}"], cwd=wt, timeout=600)
    left = fragment_names(os.listdir(os.path.join(wt, "changelog.d")))
    if left:
        raise ReleaseError("towncrier left fragments behind: " + ", ".join(left))
    changelog = Path(wt, "CHANGELOG.md").read_text(encoding="utf-8")
    if section_count(changelog, new) != 1 or changelog.count(MARKER) != 1:
        raise ReleaseError(f"CHANGELOG.md must have exactly one ## [{new}] section and one towncrier marker.")

    pyproject = Path(wt, "pyproject.toml")
    pyproject.write_text(set_project_version(pyproject.read_text(encoding="utf-8"), old, new), encoding="utf-8")
    lock = Path(wt, "uv.lock")
    lock.write_text(set_lock_version(lock.read_text(encoding="utf-8"), old, new), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in UV_ENV_DROP}
    must(["uv", "lock", "--offline"], cwd=wt, env=env, timeout=600)
    if not lock_diff_ok(must(["git", "diff", "-U0", "--", "uv.lock"], cwd=wt), old, new):
        raise ReleaseError("uv lock changed more than conductor-cli's version; refusing to release it.")

    changed = changed_paths(wt)
    stray = outside_release(changed)
    if stray:
        raise ReleaseError("Release prep changed unexpected files: " + ", ".join(stray))
    must(["git", "diff", "--check"], cwd=wt)
    return {"changelog_section": changelog_section(changelog, new), "fragments_compiled": pending,
            "files": sorted(changed)}


def open_pr(st: dict, audit: dict) -> dict:
    wt, version = st["worktree_path"], st["version"]
    section = changelog_section(Path(wt, "CHANGELOG.md").read_text(encoding="utf-8"), version)
    pin_identity()
    must(["git", "add", "-A", "--", "CHANGELOG.md", "changelog.d", "pyproject.toml", "uv.lock"], cwd=wt)
    must(["git", "commit", "-m", f"chore(release): cut {version}"], cwd=wt)
    must(["git", *GIT_AUTH, "push", "-u", "origin", st["branch"]], cwd=wt, timeout=600)
    url = must(["gh", "pr", "create", "-R", NAME_WITH_OWNER, "--base", "main", "--head", st["branch"],
                "--title", f"chore(release): cut {version}", "--body", pr_body(st, audit, section)], cwd=wt)
    view = gh_json(["pr", "view", url, "-R", NAME_WITH_OWNER, "--json", "number,url,headRefOid"])
    return {"pr_number": view["number"], "pr_url": view["url"], "head_sha": view["headRefOid"]}


def merge_tag(st: dict, pr: str, head_sha: str) -> dict:
    root, tag, version = st["repo_root"], st["tag"], st["version"]
    pin_identity()
    # CI ran on the head cut from base_sha, and the auditor saw only commits up
    # to it. A squash-merge onto a main that moved since would release commits
    # neither verified, so close the PR and let the retried pass re-cut it.
    heads = must(["git", "ls-remote", "origin", "refs/heads/main"], cwd=root).split()
    main_sha = heads[0] if heads else ""
    if main_sha != st["base_sha"]:
        closed = run(["gh", "pr", "close", pr, "-R", NAME_WITH_OWNER, "--comment",
                      f"main moved to {main_sha[:8]} while CI ran; the next release pass re-cuts {version}."])[0] == 0
        deleted = closed and run(["git", *GIT_AUTH, "push", "origin", "--delete", st["branch"]], cwd=root)[0] == 0
        then = ("Closed it and deleted its branch; the next pass re-cuts the release from the new main."
                if deleted else f"Close it and delete {st['branch']} on origin so the next pass can re-cut it.")
        raise ReleaseError(f"origin/main moved from {st['base_sha'][:8]} to {main_sha[:8] or '(unknown)'} while "
                           f"CI ran on PR #{pr}, so merging it would release unaudited, untested commits. {then}")
    rc, out, err = run(["gh", "pr", "merge", pr, "-R", NAME_WITH_OWNER, "--squash",
                        "--match-head-commit", head_sha])
    view = {}
    for _ in range(12):
        view = gh_json(["pr", "view", pr, "-R", NAME_WITH_OWNER, "--json", "state,mergeCommit"]) or {}
        if view.get("state") == "MERGED" and (view.get("mergeCommit") or {}).get("oid"):
            break
        time.sleep(5)
    if view.get("state") != "MERGED":
        raise ReleaseError(f"PR #{pr} did not merge: {err or out or view.get('state')}")
    merge_sha = view["mergeCommit"]["oid"]
    run(["git", *GIT_AUTH, "push", "origin", "--delete", st["branch"]], cwd=root)

    must(["git", "fetch", "origin", "--prune", "--tags"], cwd=root)
    if run(["git", "merge-base", "--is-ancestor", merge_sha, "origin/main"], cwd=root)[0] != 0:
        raise ReleaseError(f"Merge commit {merge_sha} is not on origin/main.")
    if must(["git", "rev-parse", f"{merge_sha}^"], cwd=root) != st["base_sha"]:
        raise ReleaseError(f"PR #{pr} merged as {merge_sha} on top of a main that moved past "
                           f"{st['base_sha'][:8]}; not tagging an untested tree. Tag {tag} by hand once CI "
                           "passes on main.")
    if project_version(must(["git", "show", f"{merge_sha}:pyproject.toml"], cwd=root)) != version:
        raise ReleaseError(f"pyproject.toml at {merge_sha} is not {version}.")
    if section_count(must(["git", "show", f"{merge_sha}:CHANGELOG.md"], cwd=root), version) != 1:
        raise ReleaseError(f"CHANGELOG.md at {merge_sha} has no single ## [{version}] section.")
    if must(["git", "tag", "--list", tag], cwd=root) or \
            must(["git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}"], cwd=root):
        raise ReleaseError(f"Tag {tag} appeared while the release PR was open; not moving it.")
    must(["git", "tag", tag, merge_sha], cwd=root)
    must(["git", *GIT_AUTH, "push", "origin", f"refs/tags/{tag}"], cwd=root)
    return {"merge_sha": merge_sha}


def run_view(run_id: int, fields: str, deadline: float) -> dict:
    """Reconnect once with a fresh gh process for a transient read failure."""
    args = ["run", "view", str(run_id), "-R", NAME_WITH_OWNER, "--json", fields]
    try:
        return gh_json(args) or {}
    except ReleaseError as exc:
        if not is_transient(str(exc)) or time.monotonic() >= deadline:
            raise
        return gh_json(args) or {}


def only_tag_tests_failed(run_id: int, deadline: float) -> bool:
    """Retry only the first test failure, never a possibly partial publication."""
    detail = run_view(run_id, "attempt,jobs", deadline)
    if detail.get("attempt") != 1:
        return False
    skipped_release = failed_test = False
    for job in detail.get("jobs") or []:
        name, conclusion = job.get("name", ""), job.get("conclusion")
        if name == "Create Release" and conclusion == "skipped":
            skipped_release = True
        elif name.startswith("Test (Python ") and conclusion == "failure":
            failed_test = True
        elif conclusion != "success":
            return False
    return skipped_release and failed_test


def verify(st: dict) -> dict:
    tag = st["tag"]
    deadline, run_id, url = time.monotonic() + RUN_APPEAR_SECONDS, None, ""
    while run_id is None:
        runs = gh_json(["run", "list", "-R", NAME_WITH_OWNER, "--workflow", "release.yml", "--branch", tag,
                        "--json", "databaseId,status,conclusion,url", "--limit", "5"]) or []
        if runs:
            run_id, url = runs[0]["databaseId"], runs[0]["url"]
        elif time.monotonic() > deadline:
            raise ReleaseError(f"No Release workflow run started for {tag} within {RUN_APPEAR_SECONDS}s.")
        else:
            time.sleep(POLL_SECONDS)
    deadline = time.monotonic() + RUN_FINISH_SECONDS
    reran = False
    while True:
        view = run_view(run_id, "status,conclusion,attempt", deadline)
        # GitHub can keep showing the completed first attempt after accepting a rerun.
        if view.get("status") == "completed" and (not reran or (view.get("attempt") or 0) >= 2):
            if (reran or view.get("conclusion") != "failure" or view.get("attempt") != 1
                    or not only_tag_tests_failed(run_id, deadline)):
                break
            pin_identity()
            must(["gh", "run", "rerun", str(run_id), "-R", NAME_WITH_OWNER, "--failed"])
            reran = True
            deadline = time.monotonic() + RUN_FINISH_SECONDS
        if time.monotonic() > deadline:
            raise ReleaseError(f"The Release workflow ({url}) did not finish within {RUN_FINISH_SECONDS}s.")
        time.sleep(POLL_SECONDS)
    if view.get("conclusion") != "success":
        raise ReleaseError(f"The Release workflow concluded {view.get('conclusion')}: {url}. "
                           f"The tag {tag} is published; fix forward, do not move it.")

    release = gh_json(["release", "view", tag, "-R", NAME_WITH_OWNER, "--json", "url,assets,isDraft"]) or {}
    assets = sorted(a.get("name", "") for a in release.get("assets") or [])
    missing = [n for n in EXPECTED_ASSETS if n not in assets]
    if not any(a.endswith(".whl") for a in assets):
        missing.append("*.whl")
    if not any(a.endswith(".tar.gz") for a in assets):
        missing.append("*.tar.gz")
    if missing:
        raise ReleaseError(f"Release {tag} is missing assets: {', '.join(missing)}.")
    # The squash-merged release commit is on main and tagged, so the local
    # branch (which git sees as unmerged) and its clean worktree can go.
    notes = cleanup(st, force=True)
    return {"release_url": release.get("url", ""), "run_url": url, "assets": assets, "cleanup": notes}


def cleanup(st: dict, *, force: bool = False) -> list[str]:
    root, notes = st["repo_root"], []
    if os.path.exists(st["worktree_path"]):
        args = ["git", "worktree", "remove", *(["--force"] if force else []), st["worktree_path"]]
        rc, _, err = run(args, cwd=root)
        notes.append(f"Removed {st['worktree_path']}." if rc == 0 else f"Kept {st['worktree_path']}: {err}")
    run(["git", "worktree", "prune"], cwd=root)
    rc, _, err = run(["git", "branch", "-D" if force else "-d", st["branch"]], cwd=root)
    notes.append(f"Deleted branch {st['branch']}." if rc == 0 else f"Kept branch {st['branch']}: {err}")
    return notes


def discard(st: dict) -> dict:
    """Dry run: throw the prepared worktree and branch away, never pushed."""
    return {"cleanup": cleanup(st, force=True)}


def main(argv: list[str]) -> dict:
    if not argv:
        return {"ok": False, "error": "Usage: release.py <subcommand> ..."}
    command, args = argv[0], argv[1:]
    try:
        if command == "state" and len(args) == 3:
            result = state(*args)
        elif command == "prepare" and len(args) == 1:
            result = prepare(json.loads(args[0]))
        elif command == "build" and len(args) == 1:
            result = build(json.loads(args[0]))
        elif command == "open-pr" and len(args) == 2:
            result = open_pr(json.loads(args[0]), json.loads(args[1]))
        elif command == "merge-tag" and len(args) == 3:
            result = merge_tag(json.loads(args[0]), args[1], args[2])
        elif command == "verify" and len(args) == 1:
            result = verify(json.loads(args[0]))
        elif command == "discard" and len(args) == 1:
            result = discard(json.loads(args[0]))
        else:
            return {"ok": False, "error": f"Bad arguments for release.py {command}."}
    except (ReleaseError, OSError, json.JSONDecodeError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "error": "", **result}


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:])))

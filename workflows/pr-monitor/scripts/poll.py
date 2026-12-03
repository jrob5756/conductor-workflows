#!/usr/bin/env python3
"""Poll GitHub open pull requests, manage debounce timers, and select PRs ready for pr-review."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from durations import format_duration
from github_auth import PREFLIGHT_ERROR_VARIABLE, is_auth_failure
from state import empty_state, load_state, save_state, state_lock

MAX_CONSECUTIVE_ERRORS = 5
GRAPHQL_PAGE_SIZE = 50
COMMAND_TIMEOUT = 60

OPEN_PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(
      states: [OPEN]
      first: 50
      after: $cursor
      orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        url
        isDraft
        createdAt
        updatedAt
        headRefOid
        author {
          __typename
          login
        }
        commits(last: 1) {
          nodes {
            commit {
              oid
              committedDate
              pushedDate
            }
          }
        }
        reviewRequests(first: 20) {
          nodes {
            requestedReviewer {
              __typename
              ... on User { login }
              ... on Bot { login }
              ... on Mannequin { login }
            }
          }
        }
        reviews(last: 50) {
          pageInfo { hasPreviousPage }
          nodes {
            state
            submittedAt
            body
            author { __typename login }
            commit { oid }
          }
        }
        reviewThreads(last: 50) {
          pageInfo { hasPreviousPage }
          nodes {
            isResolved
            comments(last: 20) {
              pageInfo { hasPreviousPage }
              nodes {
                createdAt
                author { __typename login }
                pullRequestReview { state }
              }
            }
          }
        }
        comments(last: 30) {
          pageInfo { hasPreviousPage }
          nodes {
            createdAt
            author { __typename login }
          }
        }
        timelineItems(itemTypes: [REVIEW_REQUESTED_EVENT, READY_FOR_REVIEW_EVENT], last: 20) {
          nodes {
            __typename
            ... on ReviewRequestedEvent {
              createdAt
              requestedReviewer {
                __typename
                ... on User { login }
              }
            }
            ... on ReadyForReviewEvent {
              createdAt
            }
          }
        }
      }
    }
  }
}
"""


class PollError(RuntimeError):
    def __init__(self, message: str, *, auth_error: bool = False) -> None:
        super().__init__(message)
        self.auth_error = auth_error


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def max_iso(*values: str) -> str:
    best_dt: datetime | None = None
    best_str = ""
    for val in values:
        dt = parse_iso(val)
        if dt is not None and (best_dt is None or dt > best_dt):
            best_dt = dt
            best_str = to_iso(dt)
    return best_str


def clamp_iso(value: str, now: datetime) -> datetime:
    dt = parse_iso(value)
    if dt is None or dt > now:
        return now
    return dt


def head_landed_at(sig: dict, *, after: datetime | None, now: datetime) -> datetime | None:
    """Return when the head commit landed: GitHub's push time, else its committer time.

    GitHub often leaves pushedDate null. Falling back straight to the monitor's own
    first observation would restart the debounce whenever the monitor was paused or
    restarted, so the committer time is tried first when it postdates ``after``.
    """
    for key in ("head_pushed_at", "head_committed_at"):
        landed = parse_iso(sig.get(key))
        if landed is not None and landed <= now and (after is None or landed > after):
            return landed
    return None


def is_bot_actor(actor: object) -> bool:
    if not isinstance(actor, dict):
        return False
    typename = str(actor.get("__typename") or "")
    login = str(actor.get("login") or "")
    return typename == "Bot" or login.casefold().endswith("[bot]")


def actor_login(actor: object) -> str:
    if not isinstance(actor, dict):
        return ""
    return str(actor.get("login") or "")


def run_cmd(args: list[str], *, timeout: int = COMMAND_TIMEOUT) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def fetch_conductor_status() -> tuple[dict[str, dict], dict[int, dict], dict[str, dict]]:
    """Return (running_by_id, running_by_pid, completed_by_id) from `conductor status --json`."""
    rc, out, _ = run_cmd(["conductor", "status", "--json"], timeout=20)
    if rc != 0 or not out:
        return {}, {}, {}
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return {}, {}, {}
    if not isinstance(payload, dict):
        return {}, {}, {}

    running_by_id: dict[str, dict] = {}
    running_by_pid: dict[int, dict] = {}
    for entry in payload.get("running") or []:
        if not isinstance(entry, dict):
            continue
        run_id = str(entry.get("run_id") or "")
        pid = entry.get("pid")
        if run_id:
            running_by_id[run_id] = entry
        if isinstance(pid, int) and pid > 0:
            running_by_pid[pid] = entry

    completed_by_id: dict[str, dict] = {}
    for entry in payload.get("completed") or []:
        if not isinstance(entry, dict):
            continue
        run_id = str(entry.get("run_id") or "")
        if run_id:
            completed_by_id[run_id] = entry

    return running_by_id, running_by_pid, completed_by_id


def fetch_open_prs_graphql(name_with_owner: str) -> list[dict]:
    """Fetch all open pull requests for owner/repo via paginated GraphQL."""
    parts = name_with_owner.split("/", 1)
    if len(parts) != 2:
        raise PollError(f"Invalid repository name: {name_with_owner!r}")
    owner, name = parts

    prs: list[dict] = []
    cursor: str | None = None
    while True:
        cmd = [
            "gh", "api", "graphql",
            "-F", f"owner={owner}",
            "-F", f"name={name}",
            "-f", f"query={OPEN_PRS_QUERY}",
        ]
        if cursor is not None:
            cmd.extend(["-F", f"cursor={cursor}"])
        rc, out, err = run_cmd(cmd)
        if rc != 0:
            msg = err or out or "gh api graphql failed."
            raise PollError(msg, auth_error=is_auth_failure(msg))
        try:
            payload = json.loads(out)
        except json.JSONDecodeError as exc:
            raise PollError(f"GitHub GraphQL returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise PollError("GitHub GraphQL returned a non-object response.")
        if payload.get("errors"):
            first_msg = "; ".join(
                str(item.get("message") or item)
                for item in payload["errors"]
                if isinstance(item, dict)
            ) or str(payload["errors"])
            raise PollError(f"GitHub GraphQL error: {first_msg}", auth_error=is_auth_failure(first_msg))
        repo_data = (payload.get("data") or {}).get("repository")
        if not isinstance(repo_data, dict):
            raise PollError(f"Repository {name_with_owner} was not returned by GitHub.")
        pr_conn = repo_data.get("pullRequests") or {}
        nodes = pr_conn.get("nodes") or []
        for node in nodes:
            if isinstance(node, dict):
                prs.append(node)
        page_info = pr_conn.get("pageInfo") or {}
        if page_info.get("hasNextPage") and page_info.get("endCursor"):
            cursor = str(page_info["endCursor"])
        else:
            break
    return prs


def _fetch_rest_array(endpoint: str) -> list[dict]:
    rc, out, err = run_cmd(["gh", "api", "--paginate", endpoint, "--jq", ".[]"])
    if rc != 0:
        msg = err or out or f"gh api {endpoint} failed."
        raise PollError(msg, auth_error=is_auth_failure(msg))
    items: list[dict] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            items.append(parsed)
    return items


def fallback_prior_review_rest(name_with_owner: str, pr_number: int, mine: set[str]) -> dict[str, object]:
    """Fallback REST lookup when a PR's GraphQL tail connections are truncated and missed our history."""
    reviews = _fetch_rest_array(f"repos/{name_with_owner}/pulls/{pr_number}/reviews")
    inline = _fetch_rest_array(f"repos/{name_with_owner}/pulls/{pr_number}/comments")
    convo = _fetch_rest_array(f"repos/{name_with_owner}/issues/{pr_number}/comments")

    draft_ids: set[object] = set()
    last_review_at = ""
    last_review_state = ""
    last_review_commit = ""
    last_interaction_at = ""
    has_prior = False

    for rev in reviews:
        login = actor_login(rev.get("user")).casefold()
        if login not in mine:
            continue
        state = str(rev.get("state") or "").upper()
        if state == "PENDING":
            if rev.get("id") is not None:
                draft_ids.add(rev["id"])
            continue
        has_prior = True
        ts = str(rev.get("submitted_at") or "")
        if ts and (not last_review_at or max_iso(ts, last_review_at) == to_iso(parse_iso(ts) or utc_now())):
            if not last_review_at or (parse_iso(ts) or datetime.min.replace(tzinfo=timezone.utc)) >= (
                parse_iso(last_review_at) or datetime.min.replace(tzinfo=timezone.utc)
            ):
                last_review_at = max_iso(ts)
                last_review_state = state
                if rev.get("commit_id"):
                    last_review_commit = str(rev["commit_id"])
        last_interaction_at = max_iso(last_interaction_at, ts)

    for comment in inline:
        if comment.get("pull_request_review_id") in draft_ids:
            continue
        if actor_login(comment.get("user")).casefold() in mine:
            has_prior = True
            last_interaction_at = max_iso(last_interaction_at, str(comment.get("created_at") or ""))

    for comment in convo:
        if actor_login(comment.get("user")).casefold() in mine:
            has_prior = True
            last_interaction_at = max_iso(last_interaction_at, str(comment.get("created_at") or ""))

    return {
        "has_prior_review": has_prior,
        "last_review_at": last_review_at,
        "last_review_state": last_review_state,
        "last_review_commit": last_review_commit,
        "last_interaction_at": last_interaction_at,
    }


def extract_pr_signals(
    pr: dict,
    mine: set[str],
    *,
    include_bots: bool,
    name_with_owner: str,
    rest_fallback_fn=fallback_prior_review_rest,
) -> dict[str, object]:
    """Extract normalized author, review history, and post-review update signals for one PR."""
    number = int(pr["number"])
    title = str(pr.get("title") or "")
    url = str(pr.get("url") or "")
    is_draft = bool(pr.get("isDraft"))
    created_at = max_iso(str(pr.get("createdAt") or ""))
    updated_at = max_iso(str(pr.get("updatedAt") or ""))
    head_sha = str(pr.get("headRefOid") or "")
    author = pr.get("author")
    author_name = actor_login(author)
    author_is_bot = is_bot_actor(author)

    # Latest commit timestamps
    commit_nodes = ((pr.get("commits") or {}).get("nodes") or [])
    head_pushed_at = ""
    head_committed_at = ""
    if commit_nodes and isinstance(commit_nodes[-1], dict):
        commit_obj = commit_nodes[-1].get("commit") or {}
        if isinstance(commit_obj, dict):
            head_pushed_at = max_iso(str(commit_obj.get("pushedDate") or ""))
            head_committed_at = max_iso(str(commit_obj.get("committedDate") or ""))

    # Current review requests
    req_nodes = ((pr.get("reviewRequests") or {}).get("nodes") or [])
    review_requested_from_me = False
    for node in req_nodes:
        if not isinstance(node, dict):
            continue
        reviewer = node.get("requestedReviewer")
        if actor_login(reviewer).casefold() in mine:
            review_requested_from_me = True
            break

    # Timeline events (re-review request and ready-for-review timestamps)
    timeline_nodes = ((pr.get("timelineItems") or {}).get("nodes") or [])
    latest_rerequest_at = ""
    latest_ready_for_review_at = ""
    for item in timeline_nodes:
        if not isinstance(item, dict):
            continue
        kind = item.get("__typename")
        if kind == "ReviewRequestedEvent":
            reviewer = item.get("requestedReviewer")
            if actor_login(reviewer).casefold() in mine:
                latest_rerequest_at = max_iso(latest_rerequest_at, str(item.get("createdAt") or ""))
        elif kind == "ReadyForReviewEvent":
            latest_ready_for_review_at = max_iso(latest_ready_for_review_at, str(item.get("createdAt") or ""))

    # Submitted reviews by me (ignoring PENDING drafts)
    reviews_conn = pr.get("reviews") or {}
    review_nodes = reviews_conn.get("nodes") or []
    has_prior_review = False
    last_review_at = ""
    last_review_dt: datetime | None = None
    last_review_state = ""
    last_review_commit = ""
    last_interaction_at = ""

    for rev in review_nodes:
        if not isinstance(rev, dict):
            continue
        if actor_login(rev.get("author")).casefold() not in mine:
            continue
        state = str(rev.get("state") or "").upper()
        if state == "PENDING":
            continue
        has_prior_review = True
        ts = str(rev.get("submittedAt") or "")
        dt = parse_iso(ts)
        if dt is not None:
            iso = to_iso(dt)
            last_interaction_at = max_iso(last_interaction_at, iso)
            if last_review_dt is None or dt >= last_review_dt:
                last_review_dt = dt
                last_review_at = iso
                last_review_state = state
                commit_oid = str((rev.get("commit") or {}).get("oid") or "")
                if commit_oid:
                    last_review_commit = commit_oid

    # Inline review threads: check my participation and others' replies
    threads_conn = pr.get("reviewThreads") or {}
    thread_nodes = threads_conn.get("nodes") or []
    participated_threads: list[list[dict]] = []
    threads_truncated = bool((threads_conn.get("pageInfo") or {}).get("hasPreviousPage"))

    for thread in thread_nodes:
        if not isinstance(thread, dict):
            continue
        c_conn = thread.get("comments") or {}
        if (c_conn.get("pageInfo") or {}).get("hasPreviousPage"):
            threads_truncated = True
        c_nodes = [c for c in (c_conn.get("nodes") or []) if isinstance(c, dict)]
        # Exclude PENDING review draft comments
        published = [
            c for c in c_nodes
            if str((c.get("pullRequestReview") or {}).get("state") or "").upper() != "PENDING"
        ]
        i_participated = False
        for c in published:
            if actor_login(c.get("author")).casefold() in mine:
                has_prior_review = True
                i_participated = True
                last_interaction_at = max_iso(last_interaction_at, str(c.get("createdAt") or ""))
        if i_participated:
            participated_threads.append(published)

    # Issue/conversation comments
    comments_conn = pr.get("comments") or {}
    comment_nodes = [c for c in (comments_conn.get("nodes") or []) if isinstance(c, dict)]
    for c in comment_nodes:
        if actor_login(c.get("author")).casefold() in mine:
            has_prior_review = True
            last_interaction_at = max_iso(last_interaction_at, str(c.get("createdAt") or ""))

    # Fallback to REST only when GraphQL connections were truncated and missed our prior review
    any_truncated = (
        bool((reviews_conn.get("pageInfo") or {}).get("hasPreviousPage"))
        or threads_truncated
        or bool((comments_conn.get("pageInfo") or {}).get("hasPreviousPage"))
    )
    if not has_prior_review and any_truncated and rest_fallback_fn is not None:
        fb = rest_fallback_fn(name_with_owner, number, mine)
        if fb.get("has_prior_review"):
            has_prior_review = True
            last_review_at = str(fb.get("last_review_at") or "")
            last_review_state = str(fb.get("last_review_state") or "")
            last_review_commit = str(fb.get("last_review_commit") or "")
            last_interaction_at = str(fb.get("last_interaction_at") or "")

    # Post-interaction replies/comments from others (filtered by bot setting)
    last_interaction_dt = parse_iso(last_interaction_at)
    latest_reply_at = ""
    if has_prior_review and last_interaction_dt is not None:
        for thread_comments in participated_threads:
            for c in thread_comments:
                actor = c.get("author")
                if actor_login(actor).casefold() in mine:
                    continue
                if not include_bots and is_bot_actor(actor):
                    continue
                dt = parse_iso(c.get("createdAt"))
                if dt is not None and dt > last_interaction_dt:
                    latest_reply_at = max_iso(latest_reply_at, to_iso(dt))
        for c in comment_nodes:
            actor = c.get("author")
            if actor_login(actor).casefold() in mine:
                continue
            if not include_bots and is_bot_actor(actor):
                continue
            dt = parse_iso(c.get("createdAt"))
            if dt is not None and dt > last_interaction_dt:
                latest_reply_at = max_iso(latest_reply_at, to_iso(dt))

    return {
        "number": number,
        "title": title,
        "url": url,
        "is_draft": is_draft,
        "created_at": created_at,
        "updated_at": updated_at,
        "head_sha": head_sha,
        "head_pushed_at": head_pushed_at,
        "head_committed_at": head_committed_at,
        "author": author_name,
        "author_is_bot": author_is_bot,
        "review_requested_from_me": review_requested_from_me,
        "latest_rerequest_at": latest_rerequest_at,
        "latest_ready_for_review_at": latest_ready_for_review_at,
        "has_prior_review": has_prior_review,
        "last_review_at": last_review_at,
        "last_review_state": last_review_state,
        "last_review_commit": last_review_commit,
        "last_interaction_at": last_interaction_at,
        "latest_reply_at": latest_reply_at,
    }


def reconcile_active_runs(
    state: dict[str, object],
    running_by_id: dict[str, dict],
    running_by_pid: dict[int, dict],
    completed_by_id: dict[str, dict],
    now_iso: str,
) -> list[dict[str, object]]:
    """Verify tracked active_run records against Conductor's live status and return live ones."""
    prs_map = state["prs"]
    assert isinstance(prs_map, dict)
    active_summary: list[dict[str, object]] = []

    for pr_key, entry in prs_map.items():
        if not isinstance(entry, dict):
            continue
        active = entry.get("active_run")
        if not isinstance(active, dict):
            continue
        run_id = str(active.get("run_id") or "")
        pid = active.get("pid")
        is_live = False
        if run_id and run_id in running_by_id:
            is_live = True
        elif isinstance(pid, int) and pid > 0 and pid in running_by_pid:
            is_live = True
        elif not run_id and isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
                is_live = True
            except OSError:
                is_live = False

        if is_live:
            active_summary.append({
                "pr": int(pr_key) if str(pr_key).isdigit() else pr_key,
                "run_id": run_id,
                "dashboard_url": str(active.get("dashboard_url") or ""),
                "spawned_at": str(active.get("spawned_at") or ""),
                "reason": str(active.get("reason") or ""),
            })
        else:
            rec = completed_by_id.get(run_id, {}) if run_id else {}
            entry["last_run_status"] = str(rec.get("status") or "finished")
            entry["last_run_ended_at"] = str(rec.get("ended_at") or now_iso)
            entry["last_run_error"] = str(rec.get("error_message") or "")
            entry["active_run"] = None

    return active_summary


def evaluate_poll(
    *,
    open_prs: list[dict],
    state: dict[str, object],
    config: dict[str, object],
    running_by_id: dict[str, dict],
    running_by_pid: dict[int, dict],
    completed_by_id: dict[str, dict],
    now: datetime | None = None,
    rest_fallback_fn=fallback_prior_review_rest,
) -> dict[str, object]:
    """Pure state-transition engine for a single poll tick."""
    now = now or utc_now()
    now_iso = to_iso(now)

    name_with_owner = str(config["name_with_owner"])
    gh_logins = [str(x) for x in (config.get("gh_logins") or []) if str(x)]
    mine = {x.casefold() for x in gh_logins}
    catch_up = bool(config.get("catch_up", False))
    include_bots = bool(config.get("include_bots", False))
    include_own_prs = bool(config.get("include_own_prs", False))
    only_requested = bool(config.get("only_requested", False))
    re_review_buffer_s = int(config.get("re_review_buffer_seconds", 3600))
    new_pr_buffer_s = int(config.get("new_pr_buffer_seconds", 0))
    max_concurrent = int(config.get("max_concurrent_reviews", 3))
    max_polls = int(config.get("max_polls", 0))
    session_id = str(config.get("session_id") or "")
    reset_state = bool(config.get("reset_state", False))

    if reset_state and state.get("last_session_id") != session_id:
        fresh = empty_state(name_with_owner)
        state.clear()
        state.update(fresh)

    if state.get("last_session_id") != session_id:
        state["last_session_id"] = session_id
        state["session_polls"] = 0

    state["session_polls"] = int(state.get("session_polls") or 0) + 1
    state["consecutive_errors"] = 0
    is_initial_baseline = (not state.get("initialized_at")) and (not catch_up)
    if not state.get("initialized_at"):
        state["initialized_at"] = now_iso

    active_runs = reconcile_active_runs(state, running_by_id, running_by_pid, completed_by_id, now_iso)
    prs_map = state["prs"]
    assert isinstance(prs_map, dict)

    open_keys: set[str] = set()
    ready_candidates: list[dict[str, object]] = []
    debouncing_prs: list[dict[str, object]] = []
    baselined_count = 0

    for raw_pr in open_prs:
        sig = extract_pr_signals(
            raw_pr,
            mine,
            include_bots=include_bots,
            name_with_owner=name_with_owner,
            rest_fallback_fn=rest_fallback_fn,
        )
        number = int(sig["number"])
        pr_key = str(number)
        open_keys.add(pr_key)

        author_lower = str(sig["author"]).casefold()
        if not include_own_prs and author_lower in mine:
            continue
        if not include_bots and bool(sig["author_is_bot"]):
            continue

        prev = prs_map.get(pr_key) if isinstance(prs_map.get(pr_key), dict) else {}
        entry: dict[str, object] = dict(prev)
        entry["number"] = number
        entry["title"] = sig["title"]
        entry["url"] = sig["url"]
        entry["author"] = sig["author"]

        head_sha = str(sig["head_sha"])
        prev_observed_sha = str(entry.get("observed_head_sha") or "")
        prev_observed_at = str(entry.get("observed_head_at") or "")
        if prev_observed_sha != head_sha:
            entry["observed_head_sha"] = head_sha
            entry["observed_head_at"] = now_iso

        is_draft = bool(sig["is_draft"])
        if is_draft:
            entry["was_draft"] = True
            entry["is_draft"] = True
            entry["first_ready_at"] = ""
            entry["ready_trigger"] = ""
            prs_map[pr_key] = entry
            continue

        was_draft = bool(entry.get("was_draft", False))
        entry["is_draft"] = False
        if not entry.get("first_ready_at"):
            if was_draft:
                entry["first_ready_at"] = str(sig["latest_ready_for_review_at"]) or now_iso
                entry["ready_trigger"] = "draft_ready"
            else:
                entry["first_ready_at"] = str(sig["latest_ready_for_review_at"]) or str(sig["created_at"]) or now_iso
                entry["ready_trigger"] = "new_pr"

        has_prior = bool(sig["has_prior_review"])
        if only_requested and not bool(sig["review_requested_from_me"]) and not has_prior:
            entry["was_draft"] = False
            prs_map[pr_key] = entry
            continue

        # Track live re-review request observation timestamp
        if bool(sig["review_requested_from_me"]):
            if not entry.get("observed_rerequest_at"):
                entry["observed_rerequest_at"] = now_iso
        else:
            entry["observed_rerequest_at"] = ""

        # Compute update signals if previously reviewed
        update_reasons: list[str] = []
        latest_activity_at = ""
        last_interaction_at = str(sig["last_interaction_at"])
        last_interaction_dt = parse_iso(last_interaction_at)
        last_review_commit = str(sig["last_review_commit"])
        last_review_state = str(sig["last_review_state"])
        is_approved = last_review_state == "APPROVED"

        if has_prior:
            # 1. New commits pushed since last review
            commit_changed = False
            if last_review_commit:
                commit_changed = bool(head_sha) and head_sha != last_review_commit
            elif last_interaction_dt is not None:
                commit_ts = parse_iso(sig["head_pushed_at"]) or parse_iso(sig["head_committed_at"])
                if commit_ts is not None and commit_ts > last_interaction_dt:
                    commit_changed = True
            if commit_changed:
                update_reasons.append("new_commits")
                pushed_dt = head_landed_at(sig, after=last_interaction_dt, now=now)
                prev_obs_dt = parse_iso(prev_observed_at)
                if pushed_dt is not None and (
                    prev_obs_dt is None or prev_observed_sha == head_sha or pushed_dt >= prev_obs_dt
                ):
                    commit_activity = to_iso(pushed_dt)
                else:
                    commit_activity = str(entry.get("observed_head_at") or now_iso)
                latest_activity_at = max_iso(latest_activity_at, commit_activity)

            # 2. Explicit re-review request after last interaction
            if bool(sig["review_requested_from_me"]):
                req_dt = parse_iso(sig["latest_rerequest_at"])
                if req_dt is not None and (last_interaction_dt is None or req_dt > last_interaction_dt):
                    update_reasons.append("rereview_requested")
                    latest_activity_at = max_iso(latest_activity_at, to_iso(min(req_dt, now)))
                elif req_dt is None:
                    obs_req_dt = parse_iso(entry.get("observed_rerequest_at"))
                    if obs_req_dt is not None and (last_interaction_dt is None or obs_req_dt > last_interaction_dt):
                        update_reasons.append("rereview_requested")
                        latest_activity_at = max_iso(latest_activity_at, to_iso(min(obs_req_dt, now)))

            # 3. Non-bot replies/comments after last interaction (suppressed when already APPROVED)
            if not is_approved and sig["latest_reply_at"]:
                update_reasons.append("author_reply")
                latest_activity_at = max_iso(latest_activity_at, str(sig["latest_reply_at"]))

            # Once reviewed on GitHub, any startup unreviewed baseline no longer applies
            entry["baselined_unreviewed"] = False

        # Initial baseline pass (first startup with catch_up=false)
        if is_initial_baseline:
            entry["was_draft"] = False
            if has_prior:
                entry["baselined_sha"] = head_sha
                entry["baselined_activity_at"] = latest_activity_at or last_interaction_at or now_iso
                entry["baselined_unreviewed"] = False
            else:
                entry["baselined_unreviewed"] = True
                entry["baselined_sha"] = head_sha
                entry["baselined_activity_at"] = now_iso
            baselined_count += 1
            prs_map[pr_key] = entry
            continue

        # Already has a live pr-review run — never double-spawn
        if isinstance(entry.get("active_run"), dict):
            entry["was_draft"] = False
            prs_map[pr_key] = entry
            continue

        # Path A: Previously reviewed PR
        if has_prior:
            entry["was_draft"] = False
            if not update_reasons:
                entry["debounce_since"] = ""
                prs_map[pr_key] = entry
                continue

            # Ignore updates that were already spawned or baselined
            last_spawned_sha = str(entry.get("last_spawned_sha") or "")
            last_spawned_act = str(entry.get("last_spawned_activity_at") or "")
            if last_spawned_sha == head_sha and (
                not latest_activity_at
                or (last_spawned_act and max_iso(latest_activity_at, last_spawned_act) == last_spawned_act)
            ):
                entry["debounce_since"] = ""
                prs_map[pr_key] = entry
                continue

            baselined_sha = str(entry.get("baselined_sha") or "")
            baselined_act = str(entry.get("baselined_activity_at") or "")
            if baselined_sha == head_sha and (
                not latest_activity_at
                or (baselined_act and max_iso(latest_activity_at, baselined_act) == baselined_act)
            ):
                entry["debounce_since"] = ""
                prs_map[pr_key] = entry
                continue

            anchor_iso = latest_activity_at or now_iso
            anchor_dt = clamp_iso(anchor_iso, now)
            entry["debounce_since"] = to_iso(anchor_dt)
            elapsed = (now - anchor_dt).total_seconds()
            if elapsed >= re_review_buffer_s:
                ready_candidates.append({
                    "number": number,
                    "title": sig["title"],
                    "url": sig["url"],
                    "author": sig["author"],
                    "head_sha": head_sha,
                    "reason": "updated_after_review",
                    "triggers": update_reasons,
                    "activity_at": to_iso(anchor_dt),
                    "sort_key": to_iso(anchor_dt),
                })
            else:
                remaining = int(re_review_buffer_s - elapsed)
                ready_at = to_iso(anchor_dt + timedelta(seconds=re_review_buffer_s))
                debouncing_prs.append({
                    "number": number,
                    "title": sig["title"],
                    "reason": "updated_after_review",
                    "triggers": update_reasons,
                    "remaining_seconds": remaining,
                    "ready_at": ready_at,
                })
            prs_map[pr_key] = entry
            continue

        # Path B: Unreviewed non-draft PR
        if bool(entry.get("baselined_unreviewed")):
            entry["was_draft"] = False
            prs_map[pr_key] = entry
            continue

        # An earlier attempt that never produced a GitHub review (failed, stopped, or the head
        # moved mid-review) is retried only once the head moves past the attempted commit and
        # stays quiet for the re-review buffer, so a failure on one commit cannot loop.
        last_spawned_sha = str(entry.get("last_spawned_sha") or "")
        if last_spawned_sha:
            entry["was_draft"] = False
            if not head_sha or last_spawned_sha == head_sha:
                entry["debounce_since"] = ""
                prs_map[pr_key] = entry
                continue
            pushed_dt = head_landed_at(sig, after=parse_iso(entry.get("last_spawned_at")), now=now)
            if pushed_dt is not None:
                anchor_iso = to_iso(pushed_dt)
            else:
                anchor_iso = str(entry.get("observed_head_at") or now_iso)
            anchor_dt = clamp_iso(anchor_iso, now)
            entry["debounce_since"] = to_iso(anchor_dt)
            elapsed = (now - anchor_dt).total_seconds()
            if elapsed >= re_review_buffer_s:
                ready_candidates.append({
                    "number": number,
                    "title": sig["title"],
                    "url": sig["url"],
                    "author": sig["author"],
                    "head_sha": head_sha,
                    "reason": "updated_after_attempt",
                    "triggers": ["new_commits"],
                    "activity_at": to_iso(anchor_dt),
                    "sort_key": to_iso(anchor_dt),
                })
            else:
                debouncing_prs.append({
                    "number": number,
                    "title": sig["title"],
                    "reason": "updated_after_attempt",
                    "triggers": ["new_commits"],
                    "remaining_seconds": int(re_review_buffer_s - elapsed),
                    "ready_at": to_iso(anchor_dt + timedelta(seconds=re_review_buffer_s)),
                })
            prs_map[pr_key] = entry
            continue

        trigger_reason = str(entry.get("ready_trigger") or ("draft_ready" if was_draft else "new_pr"))
        ready_anchor_iso = str(entry.get("first_ready_at") or sig["created_at"] or now_iso)
        anchor_dt = clamp_iso(ready_anchor_iso, now)
        elapsed = (now - anchor_dt).total_seconds()
        if new_pr_buffer_s <= 0 or elapsed >= new_pr_buffer_s:
            ready_candidates.append({
                "number": number,
                "title": sig["title"],
                "url": sig["url"],
                "author": sig["author"],
                "head_sha": head_sha,
                "reason": trigger_reason,
                "triggers": [trigger_reason],
                "activity_at": to_iso(anchor_dt),
                "sort_key": to_iso(anchor_dt),
            })
            entry["was_draft"] = False
        else:
            remaining = int(new_pr_buffer_s - elapsed)
            ready_at = to_iso(anchor_dt + timedelta(seconds=new_pr_buffer_s))
            debouncing_prs.append({
                "number": number,
                "title": sig["title"],
                "reason": trigger_reason,
                "triggers": [trigger_reason],
                "remaining_seconds": remaining,
                "ready_at": ready_at,
            })
        prs_map[pr_key] = entry

    # Prune closed/merged PRs that no longer have a live active run
    for pr_key in list(prs_map.keys()):
        if pr_key not in open_keys:
            entry = prs_map.get(pr_key)
            if not isinstance(entry, dict) or not isinstance(entry.get("active_run"), dict):
                prs_map.pop(pr_key, None)

    # Sort ready candidates oldest-first (FIFO) and apply max_concurrent_reviews cap
    ready_candidates.sort(key=lambda item: (str(item["sort_key"]), int(item["number"])))
    for item in ready_candidates:
        item.pop("sort_key", None)

    deferred_by_concurrency = 0
    if max_concurrent > 0:
        slots = max(0, max_concurrent - len(active_runs))
        if len(ready_candidates) > slots:
            deferred_by_concurrency = len(ready_candidates) - slots
            ready_prs = ready_candidates[:slots]
        else:
            ready_prs = ready_candidates
    else:
        ready_prs = ready_candidates

    session_polls = int(state["session_polls"])
    reached_max_polls = max_polls > 0 and session_polls >= max_polls
    should_stop = reached_max_polls and len(ready_prs) == 0

    # Compose concise human-readable status for the Conductor dashboard
    parts = [f"Watching {name_with_owner} (poll #{session_polls})"]
    if is_initial_baseline:
        parts.append(f"baselined {baselined_count} open PR(s)")
    else:
        parts.append(f"{len(ready_prs)} ready")
        if debouncing_prs:
            preview = ", ".join(
                f"#{d['number']} in {format_duration(int(d['remaining_seconds']))}"
                for d in debouncing_prs[:3]
            )
            extra = f" +{len(debouncing_prs) - 3} more" if len(debouncing_prs) > 3 else ""
            parts.append(f"{len(debouncing_prs)} debouncing ({preview}{extra})")
        if active_runs:
            parts.append(f"{len(active_runs)} active review(s)")
        if deferred_by_concurrency:
            parts.append(f"{deferred_by_concurrency} waiting for review slot")
    summary = ": ".join([parts[0], ", ".join(parts[1:])]) if len(parts) > 1 else parts[0]

    return {
        "ok": True,
        "auth_error": False,
        "transient_error": False,
        "error": "",
        "consecutive_errors": 0,
        "session_polls": session_polls,
        "should_stop": should_stop,
        "ready_prs": ready_prs,
        "debouncing_prs": debouncing_prs,
        "active_runs": active_runs,
        "spawned_total": int(state.get("spawned_total") or 0),
        "summary": summary,
        "wait_reason": summary,
    }


def poll_delay_seconds(state: dict, session_id: str, interval_s: int, now: datetime) -> float:
    """Seconds left in the poll interval since this session's previous poll finished.

    Waiting here rather than in a separate wait step makes each idle cycle a single
    Conductor iteration, doubling how long the monitor runs before max_iterations.
    The first poll of a session (startup, or retry after the authentication gate) never waits.
    """
    if interval_s <= 0 or not session_id or state.get("last_poll_session_id") != session_id:
        return 0.0
    last = parse_iso(state.get("last_poll_at"))
    if last is None:
        return 0.0
    return max(0.0, min(float(interval_s), interval_s - (now - last).total_seconds()))


def mark_poll_finished(state: dict, session_id: str) -> None:
    state["last_poll_session_id"] = session_id
    state["last_poll_at"] = to_iso(utc_now())


def emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload))
    sys.exit(0)


def main() -> None:
    raw = sys.stdin.read().strip()
    config = json.loads(raw) if raw else {}
    name_with_owner = str(config.get("name_with_owner") or "")
    state_path = Path(str(config.get("state_file") or ""))
    if not name_with_owner or not str(state_path):
        emit({
            "ok": False,
            "auth_error": False,
            "transient_error": False,
            "error": "poll.py requires name_with_owner and state_file in stdin JSON.",
            "consecutive_errors": MAX_CONSECUTIVE_ERRORS,
            "session_polls": 0,
            "should_stop": False,
            "ready_prs": [],
            "debouncing_prs": [],
            "active_runs": [],
            "spawned_total": 0,
            "summary": "Invalid poll configuration.",
            "wait_reason": "Invalid poll configuration.",
        })

    session_id = str(config.get("session_id") or "")
    delay = poll_delay_seconds(
        load_state(state_path, name_with_owner), session_id,
        int(config.get("poll_interval_seconds") or 0), utc_now(),
    )
    if delay > 0:
        time.sleep(delay)

    try:
        preflight_error = os.environ.get(PREFLIGHT_ERROR_VARIABLE)
        if preflight_error:
            raise PollError(preflight_error)
        open_prs = fetch_open_prs_graphql(name_with_owner)
        running_by_id, running_by_pid, completed_by_id = fetch_conductor_status()
        with state_lock(state_path):
            state = load_state(state_path, name_with_owner)
            result = evaluate_poll(
                open_prs=open_prs,
                state=state,
                config=config,
                running_by_id=running_by_id,
                running_by_pid=running_by_pid,
                completed_by_id=completed_by_id,
            )
            mark_poll_finished(state, session_id)
            save_state(state_path, state)
        emit(result)
    except PollError as exc:
        if exc.auth_error:
            emit({
                "ok": False,
                "auth_error": True,
                "transient_error": False,
                "error": str(exc),
                "consecutive_errors": 0,
                "session_polls": 0,
                "should_stop": False,
                "ready_prs": [],
                "debouncing_prs": [],
                "active_runs": [],
                "spawned_total": 0,
                "summary": f"GitHub authentication error: {exc}",
                "wait_reason": str(exc),
            })
        with state_lock(state_path):
            state = load_state(state_path, name_with_owner)
            consecutive = int(state.get("consecutive_errors") or 0) + 1
            state["consecutive_errors"] = consecutive
            mark_poll_finished(state, session_id)
            save_state(state_path, state)
        wait_msg = (
            f"Transient GitHub error ({consecutive}/{MAX_CONSECUTIVE_ERRORS}): "
            f"{exc} — retrying after poll interval"
        )
        emit({
            "ok": False,
            "auth_error": False,
            "transient_error": True,
            "error": str(exc),
            "consecutive_errors": consecutive,
            "session_polls": int(state.get("session_polls") or 0),
            "should_stop": False,
            "ready_prs": [],
            "debouncing_prs": [],
            "active_runs": [],
            "spawned_total": int(state.get("spawned_total") or 0),
            "summary": wait_msg,
            "wait_reason": wait_msg,
        })
    except Exception as exc:  # noqa: BLE001
        emit({
            "ok": False,
            "auth_error": False,
            "transient_error": False,
            "error": f"Unexpected poll error: {exc}",
            "consecutive_errors": MAX_CONSECUTIVE_ERRORS,
            "session_polls": 0,
            "should_stop": False,
            "ready_prs": [],
            "debouncing_prs": [],
            "active_runs": [],
            "spawned_total": 0,
            "summary": f"Unexpected poll error: {exc}",
            "wait_reason": f"Unexpected poll error: {exc}",
        })


if __name__ == "__main__":
    main()

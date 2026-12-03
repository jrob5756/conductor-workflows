from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from poll import evaluate_poll, poll_delay_seconds
from state import empty_state


T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def make_pr(
    number: int,
    *,
    title: str = "Fix bug",
    author: str = "alice",
    author_type: str = "User",
    is_draft: bool = False,
    head_sha: str = "sha1",
    created_at: datetime = T0 - timedelta(hours=2),
    pushed_at: datetime | None = T0 - timedelta(hours=2),
    reviews: list[dict] | None = None,
    threads: list[list[dict]] | None = None,
    comments: list[dict] | None = None,
    requested_reviewers: list[str] | None = None,
    timeline: list[dict] | None = None,
) -> dict:
    return {
        "number": number,
        "title": title,
        "url": f"https://github.com/org/repo/pull/{number}",
        "isDraft": is_draft,
        "createdAt": iso(created_at),
        "updatedAt": iso(pushed_at or created_at),
        "headRefOid": head_sha,
        "author": {"__typename": author_type, "login": author},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": head_sha,
                        "committedDate": iso(pushed_at or created_at),
                        "pushedDate": iso(pushed_at) if pushed_at is not None else None,
                    }
                }
            ]
        },
        "reviewRequests": {
            "nodes": [
                {"requestedReviewer": {"__typename": "User", "login": login}}
                for login in (requested_reviewers or [])
            ]
        },
        "reviews": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": reviews or [],
        },
        "reviewThreads": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {
                    "isResolved": False,
                    "comments": {
                        "pageInfo": {"hasPreviousPage": False},
                        "nodes": thread_comments,
                    },
                }
                for thread_comments in (threads or [])
            ],
        },
        "comments": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": comments or [],
        },
        "timelineItems": {"nodes": timeline or []},
    }


def make_review(login: str, state: str, at: datetime, commit_oid: str) -> dict:
    return {
        "state": state,
        "submittedAt": iso(at),
        "body": "Looks good" if state == "APPROVED" else "Please fix X",
        "author": {"__typename": "User", "login": login},
        "commit": {"oid": commit_oid},
    }


def make_comment(login: str, at: datetime, *, typename: str = "User", review_state: str = "COMMENTED") -> dict:
    return {
        "createdAt": iso(at),
        "author": {"__typename": typename, "login": login},
        "pullRequestReview": {"state": review_state},
    }


def base_config(**overrides) -> dict:
    cfg = {
        "name_with_owner": "org/repo",
        "gh_logins": ["me", "me-work"],
        "session_id": "sess1",
        "re_review_buffer_seconds": 3600,
        "new_pr_buffer_seconds": 0,
        "max_concurrent_reviews": 3,
        "max_polls": 0,
        "catch_up": False,
        "include_bots": False,
        "include_own_prs": False,
        "only_requested": False,
        "reset_state": False,
    }
    cfg.update(overrides)
    return cfg


class PollStateMachineTests(unittest.TestCase):
    def test_baseline_ignores_existing_open_prs_but_tracks_draft_transition_and_new_prs(self):
        state = empty_state("org/repo")
        existing_open = make_pr(1, head_sha="aaa")
        existing_draft = make_pr(2, is_draft=True, head_sha="bbb")

        r1 = evaluate_poll(
            open_prs=[existing_open, existing_draft],
            state=state,
            config=base_config(catch_up=False),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0,
        )
        self.assertEqual(r1["ready_prs"], [])
        self.assertIn("baselined 1 open PR(s)", r1["summary"])

        # Poll 2: existing_open gets a commit (still unreviewed -> ignored),
        # existing_draft becomes ready -> spawns, brand-new PR #3 -> spawns.
        existing_open_updated = make_pr(1, head_sha="aaa2", pushed_at=T0 + timedelta(minutes=5))
        now_ready = make_pr(
            2,
            is_draft=False,
            head_sha="bbb",
            timeline=[{"__typename": "ReadyForReviewEvent", "createdAt": iso(T0 + timedelta(minutes=4))}],
        )
        brand_new = make_pr(3, head_sha="ccc", created_at=T0 + timedelta(minutes=5))

        r2 = evaluate_poll(
            open_prs=[existing_open_updated, now_ready, brand_new],
            state=state,
            config=base_config(catch_up=False),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0 + timedelta(minutes=6),
        )
        ready_by_num = {item["number"]: item for item in r2["ready_prs"]}
        self.assertEqual(set(ready_by_num.keys()), {2, 3})
        self.assertEqual(ready_by_num[2]["reason"], "draft_ready")
        self.assertEqual(ready_by_num[3]["reason"], "new_pr")

    def test_catch_up_queues_existing_unreviewed_and_stale_updated_prs(self):
        state = empty_state("org/repo")
        unreviewed = make_pr(10, head_sha="a1")
        reviewed_old_update = make_pr(
            11,
            head_sha="b2",
            pushed_at=T0 - timedelta(minutes=90),
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=3), "b1")],
        )
        reviewed_fresh_update = make_pr(
            12,
            head_sha="c2",
            pushed_at=T0 - timedelta(minutes=20),
            reviews=[make_review("me-work", "CHANGES_REQUESTED", T0 - timedelta(hours=3), "c1")],
        )

        res = evaluate_poll(
            open_prs=[unreviewed, reviewed_old_update, reviewed_fresh_update],
            state=state,
            config=base_config(catch_up=True),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0,
        )
        self.assertEqual([item["number"] for item in res["ready_prs"]], [10, 11])
        self.assertEqual([item["number"] for item in res["debouncing_prs"]], [12])
        self.assertEqual(res["debouncing_prs"][0]["remaining_seconds"], 40 * 60)

    def test_debounce_resets_when_author_pushes_multiple_commits(self):
        state = empty_state("org/repo")
        reviewed_pr = make_pr(
            20,
            head_sha="sha1",
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=2), "sha1")],
        )
        # Baseline at T0
        evaluate_poll(
            open_prs=[reviewed_pr],
            state=state,
            config=base_config(),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0,
        )

        # Commit 1 pushed at T0 + 10m -> debouncing (50m left at T0 + 20m)
        commit1 = make_pr(
            20,
            head_sha="sha2",
            pushed_at=T0 + timedelta(minutes=10),
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=2), "sha1")],
        )
        r1 = evaluate_poll(
            open_prs=[commit1],
            state=state,
            config=base_config(),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0 + timedelta(minutes=20),
        )
        self.assertEqual(r1["ready_prs"], [])
        self.assertEqual(r1["debouncing_prs"][0]["remaining_seconds"], 50 * 60)

        # Commit 2 pushed at T0 + 50m -> timer resets! At T0 + 75m (65m after commit1, 25m after commit2) still debouncing
        commit2 = make_pr(
            20,
            head_sha="sha3",
            pushed_at=T0 + timedelta(minutes=50),
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=2), "sha1")],
        )
        r2 = evaluate_poll(
            open_prs=[commit2],
            state=state,
            config=base_config(),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0 + timedelta(minutes=75),
        )
        self.assertEqual(r2["ready_prs"], [])
        self.assertEqual(r2["debouncing_prs"][0]["remaining_seconds"], 35 * 60)

        # At T0 + 110m (60m after commit2) -> ready!
        r3 = evaluate_poll(
            open_prs=[commit2],
            state=state,
            config=base_config(),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0 + timedelta(minutes=110),
        )
        self.assertEqual([item["number"] for item in r3["ready_prs"]], [20])
        self.assertEqual(r3["ready_prs"][0]["head_sha"], "sha3")
        self.assertEqual(r3["ready_prs"][0]["triggers"], ["new_commits"])

    def test_author_reply_and_rereview_trigger_but_thanks_after_approval_does_not(self):
        state = empty_state("org/repo")
        approved_pr = make_pr(
            30,
            head_sha="sha1",
            reviews=[make_review("me", "APPROVED", T0 - timedelta(hours=2), "sha1")],
            comments=[make_comment("alice", T0 - timedelta(minutes=90))],
        )
        commented_pr = make_pr(
            31,
            head_sha="sha1",
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=2), "sha1")],
            threads=[[
                make_comment("me", T0 - timedelta(hours=2)),
                make_comment("alice", T0 - timedelta(minutes=70)),
            ]],
        )
        approved_rerequested = make_pr(
            32,
            head_sha="sha1",
            reviews=[make_review("me", "APPROVED", T0 - timedelta(hours=2), "sha1")],
            requested_reviewers=["me"],
            timeline=[{
                "__typename": "ReviewRequestedEvent",
                "createdAt": iso(T0 - timedelta(minutes=65)),
                "requestedReviewer": {"__typename": "User", "login": "me"},
            }],
        )

        res = evaluate_poll(
            open_prs=[approved_pr, commented_pr, approved_rerequested],
            state=state,
            config=base_config(catch_up=True),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0,
        )
        ready = {item["number"]: item for item in res["ready_prs"]}
        self.assertNotIn(30, ready)  # Plain comment after APPROVED must not trigger re-review
        self.assertIn(31, ready)
        self.assertIn("author_reply", ready[31]["triggers"])
        self.assertIn(32, ready)
        self.assertIn("rereview_requested", ready[32]["triggers"])

    def test_bot_comments_do_not_trigger_reply_rereview_by_default(self):
        state = empty_state("org/repo")
        pr = make_pr(
            35,
            head_sha="sha1",
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=2), "sha1")],
            comments=[make_comment("codecov[bot]", T0 - timedelta(minutes=70), typename="Bot")],
        )
        res = evaluate_poll(
            open_prs=[pr],
            state=state,
            config=base_config(catch_up=True, include_bots=False),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0,
        )
        self.assertEqual(res["ready_prs"], [])

    def test_filters_own_prs_bots_and_only_requested(self):
        state = empty_state("org/repo")
        own_pr = make_pr(40, author="me-work")
        bot_pr = make_pr(41, author="dependabot[bot]", author_type="Bot")
        other_pr = make_pr(42, author="alice")
        requested_pr = make_pr(43, author="bob", requested_reviewers=["me"])

        res = evaluate_poll(
            open_prs=[own_pr, bot_pr, other_pr, requested_pr],
            state=state,
            config=base_config(catch_up=True),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0,
        )
        self.assertEqual([item["number"] for item in res["ready_prs"]], [42, 43])

        state2 = empty_state("org/repo")
        res_req = evaluate_poll(
            open_prs=[own_pr, bot_pr, other_pr, requested_pr],
            state=state2,
            config=base_config(catch_up=True, only_requested=True),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0,
        )
        self.assertEqual([item["number"] for item in res_req["ready_prs"]], [43])

    def test_active_run_prevents_duplicate_and_finished_post_nothing_does_not_loop(self):
        state = empty_state("org/repo")
        state["initialized_at"] = iso(T0 - timedelta(hours=3))
        state["prs"]["50"] = {
            "number": 50,
            "active_run": {
                "run_id": "run123",
                "pid": 9999,
                "dashboard_url": "http://127.0.0.1:8123",
                "spawned_at": iso(T0 - timedelta(minutes=10)),
                "reason": "updated_after_review",
            },
            "last_spawned_sha": "sha2",
            "last_spawned_activity_at": iso(T0 - timedelta(minutes=75)),
            "last_spawned_reason": "updated_after_review",
        }
        pr = make_pr(
            50,
            head_sha="sha2",
            pushed_at=T0 - timedelta(minutes=75),
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=3), "sha1")],
        )

        # While run123 is live -> do not spawn
        r1 = evaluate_poll(
            open_prs=[pr],
            state=state,
            config=base_config(),
            running_by_id={"run123": {"run_id": "run123", "pid": 9999}},
            running_by_pid={9999: {"run_id": "run123", "pid": 9999}},
            completed_by_id={},
            now=T0,
        )
        self.assertEqual(r1["ready_prs"], [])
        self.assertEqual(len(r1["active_runs"]), 1)

        # Once run123 finishes without posting to GitHub ("Post nothing") -> still do not re-spawn for sha2
        r2 = evaluate_poll(
            open_prs=[pr],
            state=state,
            config=base_config(),
            running_by_id={},
            running_by_pid={},
            completed_by_id={"run123": {"run_id": "run123", "status": "completed", "ended_at": iso(T0)}},
            now=T0 + timedelta(minutes=5),
        )
        self.assertEqual(r2["ready_prs"], [])
        self.assertEqual(r2["active_runs"], [])
        self.assertEqual(state["prs"]["50"]["last_run_status"], "completed")

        # When author pushes sha3 -> debounces and eventually spawns again!
        pr_sha3 = make_pr(
            50,
            head_sha="sha3",
            pushed_at=T0 + timedelta(minutes=10),
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=3), "sha1")],
        )
        r3 = evaluate_poll(
            open_prs=[pr_sha3],
            state=state,
            config=base_config(),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0 + timedelta(minutes=75),
        )
        self.assertEqual([item["number"] for item in r3["ready_prs"]], [50])

    def test_failed_initial_review_retries_only_after_head_moves_and_buffer(self):
        state = empty_state("org/repo")
        state["initialized_at"] = iso(T0 - timedelta(hours=3))
        state["prs"]["63"] = {
            "number": 63,
            "first_ready_at": iso(T0 - timedelta(minutes=30)),
            "ready_trigger": "draft_ready",
            "last_spawned_sha": "sha1",
            "last_spawned_reason": "draft_ready",
            "last_run_status": "failed",
            "observed_head_sha": "sha1",
        }

        def poll_at(pr, now):
            return evaluate_poll(
                open_prs=[pr], state=state, config=base_config(),
                running_by_id={}, running_by_pid={}, completed_by_id={}, now=now,
            )

        same_head = poll_at(make_pr(63, head_sha="sha1", pushed_at=T0 - timedelta(minutes=40)), T0)
        self.assertEqual(same_head["ready_prs"], [])
        self.assertEqual(same_head["debouncing_prs"], [])

        moved = make_pr(63, head_sha="sha2", pushed_at=T0 - timedelta(minutes=25))
        waiting = poll_at(moved, T0)
        self.assertEqual(waiting["ready_prs"], [])
        self.assertEqual(waiting["debouncing_prs"][0]["reason"], "updated_after_attempt")
        self.assertEqual(waiting["debouncing_prs"][0]["remaining_seconds"], 35 * 60)

        ready = poll_at(moved, T0 + timedelta(minutes=35))
        self.assertEqual([item["reason"] for item in ready["ready_prs"]], ["updated_after_attempt"])
        self.assertEqual(ready["ready_prs"][0]["head_sha"], "sha2")

    def test_missing_push_time_debounces_from_commit_time_not_first_observation(self):
        state = empty_state("org/repo")
        state["initialized_at"] = iso(T0 - timedelta(days=1))
        state["prs"]["70"] = {
            "number": 70,
            "observed_head_sha": "sha1",
            "observed_head_at": iso(T0 - timedelta(hours=6)),
        }
        pr = make_pr(
            70,
            head_sha="sha2",
            pushed_at=T0 - timedelta(hours=2),
            reviews=[make_review("me", "COMMENTED", T0 - timedelta(hours=5), "sha1")],
        )
        pr["commits"]["nodes"][0]["commit"]["pushedDate"] = None

        # The monitor first sees sha2 now (e.g. after a pause), but it landed two hours ago
        res = evaluate_poll(
            open_prs=[pr], state=state, config=base_config(),
            running_by_id={}, running_by_pid={}, completed_by_id={}, now=T0,
        )
        self.assertEqual([item["activity_at"] for item in res["ready_prs"]], [iso(T0 - timedelta(hours=2))])

    def test_poll_delay_waits_out_interval_only_within_a_session(self):
        state = {"last_poll_session_id": "s1", "last_poll_at": iso(T0 - timedelta(seconds=60))}
        self.assertEqual(poll_delay_seconds(state, "s1", 300, T0), 240)
        self.assertEqual(poll_delay_seconds(state, "s2", 300, T0), 0)
        self.assertEqual(poll_delay_seconds(state, "s1", 300, T0 + timedelta(minutes=10)), 0)
        # A clock that moved backwards never stretches the wait past one interval
        self.assertEqual(poll_delay_seconds(state, "s1", 300, T0 - timedelta(hours=1)), 300)

    def test_max_concurrent_reviews_caps_fifo_and_prunes_closed_prs(self):
        state = empty_state("org/repo")
        state["initialized_at"] = iso(T0 - timedelta(hours=3))
        state["prs"]["99"] = {"number": 99, "title": "Closed PR"}
        state["prs"]["100"] = {
            "number": 100,
            "active_run": {"run_id": "live1", "pid": 1111, "dashboard_url": "", "spawned_at": iso(T0), "reason": "new_pr"},
        }
        prs = [
            make_pr(100, head_sha="x0", created_at=T0 - timedelta(minutes=50)),
            make_pr(101, head_sha="x1", created_at=T0 - timedelta(minutes=30)),
            make_pr(102, head_sha="x2", created_at=T0 - timedelta(minutes=20)),
            make_pr(103, head_sha="x3", created_at=T0 - timedelta(minutes=10)),
        ]
        res = evaluate_poll(
            open_prs=prs,
            state=state,
            config=base_config(max_concurrent_reviews=2),
            running_by_id={"live1": {"run_id": "live1", "pid": 1111}},
            running_by_pid={1111: {"run_id": "live1", "pid": 1111}},
            completed_by_id={},
            now=T0,
        )
        # 1 active run + cap 2 -> only 1 slot available -> oldest PR (#101) chosen
        self.assertEqual([item["number"] for item in res["ready_prs"]], [101])
        self.assertNotIn("99", state["prs"])

    def test_draft_ready_with_new_pr_buffer_does_not_reset_timer(self):
        state = empty_state("org/repo")
        draft = make_pr(60, is_draft=True, head_sha="d1")
        evaluate_poll(
            open_prs=[draft],
            state=state,
            config=base_config(new_pr_buffer_seconds=600),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0,
        )

        ready_pr = make_pr(
            60,
            is_draft=False,
            head_sha="d1",
            timeline=[{"__typename": "ReadyForReviewEvent", "createdAt": iso(T0 + timedelta(minutes=2))}],
        )
        # At T0+5m (3m after ready) -> debouncing 7m remaining
        r1 = evaluate_poll(
            open_prs=[ready_pr],
            state=state,
            config=base_config(new_pr_buffer_seconds=600),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0 + timedelta(minutes=5),
        )
        self.assertEqual(r1["ready_prs"], [])
        self.assertEqual(r1["debouncing_prs"][0]["remaining_seconds"], 7 * 60)

        # At T0+13m (11m after ready) -> ready with reason draft_ready
        r2 = evaluate_poll(
            open_prs=[ready_pr],
            state=state,
            config=base_config(new_pr_buffer_seconds=600),
            running_by_id={},
            running_by_pid={},
            completed_by_id={},
            now=T0 + timedelta(minutes=13),
        )
        self.assertEqual([item["number"] for item in r2["ready_prs"]], [60])
        self.assertEqual(r2["ready_prs"][0]["reason"], "draft_ready")


if __name__ == "__main__":
    unittest.main()

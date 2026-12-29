import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import finish_case  # noqa: E402
import poll  # noqa: E402
from common import empty_state, utc_now  # noqa: E402
from test_detect import write_log  # noqa: E402

FAILED = [
    ("agent_started", {"agent_name": "build"}),
    ("script_failed", {"agent_name": "build", "error_type": "ScriptError", "message": "boom"}),
    ("workflow_failed", {"error_type": "ScriptError", "message": "boom", "agent_name": "build"}),
]
OPEN = [("agent_started", {"agent_name": "plan"})]


class PollScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.logs = Path(self.tmp.name)
        self.cfg = {"log_dir": str(self.logs), "engine_dir": "", "loop_threshold": 0, "stall_after_seconds": 0}
        self.state = empty_state()
        patcher = mock.patch.object(poll, "registered_runs", return_value={})
        self.registry = patcher.start()
        self.addCleanup(patcher.stop)
        alive = mock.patch.object(poll, "pid_alive", return_value=False)
        self.alive = alive.start()
        self.addCleanup(alive.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, baseline_only=False):
        found = poll.scan(self.state, self.cfg, now=5000.0, baseline_only=baseline_only)
        return [poll.record_occurrence(self.state, occ, "2026-12-03T00:00:00Z", queue=True) for occ in found]

    def test_baseline_reads_existing_runs_without_queuing_them(self):
        write_log(self.logs, FAILED, name="old.events.jsonl")
        self.assertEqual(self.scan(baseline_only=True), [])
        self.assertTrue(self.state["runs"]["old.events.jsonl"]["finished"])
        write_log(self.logs, FAILED, name="new.events.jsonl")
        [(fp, queued)] = self.scan()
        self.assertTrue(queued)
        self.assertEqual(self.state["queue"], [fp])

    def test_recurrence_bumps_the_count_and_only_requeues_skipped_problems(self):
        write_log(self.logs, FAILED, name="a.events.jsonl")
        [(fp, _)] = self.scan()
        self.state["queue"].clear()
        self.state["signatures"][fp]["status"] = "filed"
        write_log(self.logs, FAILED, name="b.events.jsonl")
        [(_, queued)] = self.scan()
        self.assertFalse(queued)
        self.assertEqual(self.state["signatures"][fp]["count"], 2)

        self.state["signatures"][fp]["status"] = "skipped"
        write_log(self.logs, FAILED, name="c.events.jsonl")
        [(_, queued)] = self.scan()
        self.assertTrue(queued)

    def test_finished_runs_are_read_once(self):
        write_log(self.logs, FAILED, name="a.events.jsonl")
        self.assertEqual(len(self.scan()), 1)
        self.assertEqual(self.scan(), [])

    def test_crash_needs_a_registered_run_whose_process_is_gone(self):
        path = write_log(self.logs, OPEN, name="gone.events.jsonl")
        self.assertEqual(self.scan(), [])
        self.state["runs"].clear()
        self.registry.return_value = {str(path.resolve()): 4242}
        [(fp, _)] = self.scan()
        self.assertEqual(self.state["signatures"][fp]["kind"], "crashed")


class FinishCaseTests(unittest.TestCase):
    CFG = {"engine_repo": "microsoft/conductor", "workflows_repo": "jrob5756/conductor-workflows",
           "conductor_version": "0.1.47"}

    def test_filing_refuses_a_leaky_draft_without_calling_gh(self):
        cfg = {**self.CFG, "draft": {"title": "t", "body": "seen as alice"},
               "check": {"target_repo": "microsoft/conductor"}}
        with mock.patch.object(finish_case, "gh") as gh:
            result = finish_case.file_issue(cfg, "rmfp1", {"count": 1}, {"alice": "local username"})
        gh.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertIn("local username", result["error"])

    def test_filing_creates_the_issue_with_the_fingerprint_footer(self):
        cfg = {**self.CFG, "draft": {"title": "Engine drops events", "body": "Generic body."},
               "check": {"target_repo": "microsoft/conductor"}}
        with mock.patch.object(finish_case, "gh", return_value=(0, "https://github.com/microsoft/conductor/issues/9", "")) as gh:
            result = finish_case.file_issue(cfg, "rmfp1", {"count": 3}, {})
        args, body = gh.call_args.args
        self.assertEqual(args[:4], ["issue", "create", "-R", "microsoft/conductor"])
        self.assertIn("fingerprint `rmfp1`", body)
        self.assertIn("seen 3 time(s)", body)
        self.assertEqual(result["issue_url"], "https://github.com/microsoft/conductor/issues/9")

    def test_duplicates_get_a_comment_instead(self):
        dup = "https://github.com/microsoft/conductor/issues/4"
        cfg = {**self.CFG, "draft": {"title": "t", "body": "More evidence."},
               "check": {"target_repo": "microsoft/conductor", "duplicate_of": dup}}
        with mock.patch.object(finish_case, "gh", return_value=(0, dup + "#issuecomment-1", "")) as gh:
            result = finish_case.file_issue(cfg, "rmfp1", {"count": 1}, {})
        self.assertEqual(gh.call_args.args[0], ["issue", "comment", dup])
        self.assertTrue(result["commented"])


if __name__ == "__main__":
    unittest.main()


class SupervisorHandOffTests(unittest.TestCase):
    def test_workflow_bugs_go_to_an_active_supervisor_that_watches_them(self):
        import leak_check
        from common import to_iso
        from datetime import timedelta

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"last_poll_at": to_iso(utc_now()), "watch": ["inbox-monitor"]}))
            self.assertTrue(leak_check.handed_to_supervisor("inbox-monitor", path=path))
            self.assertFalse(leak_check.handed_to_supervisor("ship", path=path))
            # Scheduled passes: an hour apart overnight, or a long fix pass, still count as active.
            between_passes = utc_now() + timedelta(hours=4)
            self.assertTrue(leak_check.handed_to_supervisor("inbox-monitor", path=path, now=between_passes))
            stale = utc_now() + timedelta(hours=6)
            self.assertFalse(leak_check.handed_to_supervisor("inbox-monitor", path=path, now=stale))
            self.assertFalse(leak_check.handed_to_supervisor("inbox-monitor", path=Path(tmp) / "missing.json"))

    def test_engine_bugs_the_supervisor_hands_over_are_adopted_and_reopened_once(self):
        state = empty_state()
        state["signatures"] = {
            "closed": {"status": "dismissed", "reason": "handed to the supervisor", "runs": ["a.events.jsonl"],
                       "kind": "workflow_failed", "step": "poll"},
            "noise": {"status": "dismissed", "runs": ["a.events.jsonl"], "kind": "parse_recovery", "step": "poll"},
            "open": {"status": "analyzing", "runs": ["b.events.jsonl"], "kind": "step_failed", "step": ""},
            "other": {"status": "dismissed", "runs": ["c.events.jsonl"], "kind": "workflow_failed", "step": "poll"},
        }
        handoffs = {"a.events.jsonl": {"verdict": "engine", "step": "poll", "reason": "cache deleted"},
                    "b.events.jsonl": {"verdict": "engine"}}
        notes = poll.adopt_handoffs(state, handoffs, utc_now())
        self.assertEqual(len(notes), 1)
        self.assertEqual(state["queue"], ["closed"])
        self.assertEqual(state["signatures"]["closed"]["status"], "queued")
        self.assertEqual(state["signatures"]["closed"]["handoff_reason"], "cache deleted")
        self.assertNotIn("reason", state["signatures"]["closed"])
        self.assertEqual(state["signatures"]["open"]["handoff"], "engine")
        self.assertEqual(state["signatures"]["open"]["status"], "analyzing")
        self.assertNotIn("handoff", state["signatures"]["noise"], "the same run's schema repair is another case")
        self.assertNotIn("handoff", state["signatures"]["other"])
        state["signatures"]["closed"]["status"] = "dismissed"
        self.assertEqual(poll.adopt_handoffs(state, handoffs, utc_now()), [], "reopened only once")

    def test_backlog_is_reported_as_degraded_health(self):
        self.assertEqual(poll.health(3)["status"], "ok")
        self.assertEqual(poll.health(poll.BACKLOG_WARNING + 1)["status"], "degraded")


class BootstrapTests(unittest.TestCase):
    def test_registry_cache_snapshot_reads_the_meta_index_and_fetches_unmaterialized_workflows(self):
        import bootstrap

        with tempfile.TemporaryDirectory() as tmp:
            root, meta = Path(tmp) / "public" / "abc123", Path(tmp) / "public" / "_meta" / "abc123"
            (root / "workflows" / "run-monitor").mkdir(parents=True)
            (root / "workflows" / "run-monitor" / "workflow.yaml").write_text("workflow:\n  name: run-monitor\n")
            meta.mkdir(parents=True)
            (meta / "index.yaml").write_text("workflows:\n  run-monitor:\n    path: workflows/run-monitor/workflow.yaml\n"
                                             "  sdd-plan:\n    path: workflows/sdd/plan.yaml\n")
            source = {"registry_type": "github", "source": "o/r", "full_sha": "f" * 40}
            (meta / "source.json").write_text(json.dumps(source))
            fetched = []

            def fetch(src, rel):
                fetched.append((src, rel))
                return "workflow:\n  name: plan\n"

            registry_root, public = bootstrap.public_workflows(str(root / "workflows" / "run-monitor"), fetch=fetch)
            self.assertEqual(registry_root, str(root.resolve()))
            self.assertEqual(public, {"run-monitor": "workflows/run-monitor/workflow.yaml",
                                      "plan": "workflows/sdd/plan.yaml"})
            self.assertEqual(fetched, [(source, "workflows/sdd/plan.yaml")])


class IssueRunTests(unittest.TestCase):
    def test_old_cost_backlog_and_lost_analysis_are_not_dispatched(self):
        state = empty_state()
        state["queue"] = ["cost", "failure"]
        state["signatures"] = {
            "failure": {"kind": "step_failed", "status": "queued"},
            "cost": {"kind": "cost_outlier", "status": "queued"},
            "lost": {"kind": "cost_outlier", "status": "analyzing", "run_id": "old"},
            "live": {"kind": "cost_outlier", "status": "analyzing", "run_id": "active"},
        }
        count, _ = poll.reconcile_issue_runs(state, utc_now(), alive=lambda run: run == "active")
        self.assertEqual(count, 1)
        self.assertEqual(state["queue"], ["failure"])
        self.assertEqual(state["signatures"]["live"]["status"], "analyzing")
        for fp in ("cost", "lost"):
            self.assertEqual(state["signatures"][fp]["status"], "reported")

    def test_lost_issue_runs_are_requeued_once_then_parked(self):
        from datetime import timedelta
        from common import to_iso, utc_now

        now = utc_now()
        old = to_iso(now - timedelta(hours=1))
        state = empty_state()
        state["signatures"] = {
            "live": {"status": "analyzing", "run_id": "aaa", "spawned_at": old, "spawns": 1},
            "lost": {"status": "analyzing", "run_id": "bbb", "spawned_at": old, "spawns": 1},
            "lost_twice": {"status": "analyzing", "run_id": "ccc", "spawned_at": old, "spawns": 2},
            "launching": {"status": "analyzing", "spawned_at": to_iso(now)},
            "filed": {"status": "filed"},
        }
        open_runs, notes = poll.reconcile_issue_runs(state, now, alive=lambda run_id: run_id == "aaa")
        self.assertEqual(open_runs, 2)
        self.assertEqual(state["queue"], ["lost"])
        self.assertEqual(state["signatures"]["lost_twice"]["status"], "error")
        self.assertEqual(len(notes), 2)

    def test_decision_model_closes_only_confident_non_bugs(self):
        import dispatch

        public, private = {"public": True}, {"public": False}
        verdict = lambda v, p: {"verdict": v, "probability": p, "model": "dm"}  # noqa: E731
        self.assertIn("environment", dispatch.closes(public, verdict("environment", 0.9)))
        self.assertIn("noise", dispatch.closes(public, verdict("noise", 0.99)))
        self.assertIn("private workflow", dispatch.closes(private, verdict("workflow", 0.9)))
        self.assertEqual(dispatch.closes(public, verdict("workflow", 0.99)), "")
        self.assertEqual(dispatch.closes(public, verdict("engine", 0.99)), "")
        self.assertEqual(dispatch.closes(public, verdict("environment", 0.6)), "")
        self.assertEqual(dispatch.closes(public, {}), "")

    def test_decision_step_answers_become_verdicts(self):
        import dispatch

        answer = {"ok": True, "model": "dm-2", "verdict": {"value": "noise", "probabilities": {"noise": 0.91, "engine": 0.09}}}
        self.assertEqual(dispatch.verdict_from(answer, "dm"), {"verdict": "noise", "probability": 0.91, "model": "dm-2"})
        self.assertEqual(dispatch.verdict_from({**answer, "ok": False, "error_kind": "refused"}, "dm"), {})
        self.assertEqual(dispatch.verdict_from({}, "dm"), {})

    def test_dispatch_launches_run_issue_up_to_the_cap_and_records_the_run(self):
        import dispatch
        import io
        from contextlib import redirect_stdout
        from common import load_state, save_state

        class Proc:
            returncode = 0
            stdout = "Dashboard: http://127.0.0.1:5000\nrun_id: 0a1b2c3d\n"
            stderr = ""

        def run(step, cfg, **kwargs):
            out = io.StringIO()
            with mock.patch.object(dispatch, "read_stdin_json", return_value=cfg), \
                    mock.patch.object(dispatch, "existing_issue", return_value=""), \
                    mock.patch.object(dispatch, "build_case", side_effect=lambda cfg, fp, sig: {**case, "bundle": fp}), \
                    redirect_stdout(out), self.assertRaises(SystemExit):
                step(**kwargs)
            return json.loads(out.getvalue())

        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state = empty_state()
            state["queue"] = ["fp1", "fp2", "fp3", "fp4"]
            state["signatures"] = {fp: {"status": "queued", "count": 1, "occurrences": [{}]} for fp in state["queue"]}
            state["signatures"]["fp4"]["handoff"] = "engine"
            save_state(state_path, state)
            cfg = {"state_file": str(state_path), "engine_repo": "o/e", "workflows_repo": "o/w", "max_open_issues": 2,
                   "issue_workflow": "run-issue", "decision_model": "dm", "autopilot": False}
            case = {"kind": "step_failed", "workflow_label": "w", "public": True}
            picked = run(dispatch.pick, cfg)
            self.assertEqual([c["fp"] for c in picked["cases"]], ["fp1", "fp2", "fp3", "fp4"])
            self.assertEqual([t["fp"] for t in picked["triage"]], ["fp1", "fp2", "fp3"], "a hand-off skips the decision model")
            noise = {"ok": True, "model": "dm", "verdict": {"value": "noise", "probabilities": {"noise": 0.95}}}
            answers = {"fp1": noise, "fp2": {"ok": True, "verdict": {"value": "engine", "probabilities": {"engine": 0.9}}},
                       "fp3": {"ok": False, "error_kind": "timeout"}, "fp4": noise}
            result = run(dispatch.main, {**cfg, "pick": picked, "answers": answers},
                         runner=lambda command, **kwargs: calls.append(command) or Proc())
            saved = load_state(state_path)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["child_run_ids"], ["0a1b2c3d", "0a1b2c3d"])
        self.assertIn("fingerprint=fp2", calls[0])
        self.assertIn("fingerprint=fp3", calls[1])
        self.assertIn("decision_model=dm", calls[0], "run-issue uses the monitor's decision model")
        self.assertEqual(saved["signatures"]["fp1"]["status"], "dismissed")
        self.assertEqual((saved["signatures"]["fp2"]["status"], saved["signatures"]["fp2"]["run_id"]), ("analyzing", "0a1b2c3d"))
        self.assertEqual((saved["queue"], saved["signatures"]["fp4"]["status"]), (["fp4"], "queued"))
        self.assertEqual((result["open_issues"], result["queued"], len(result["dismissed"])), (2, 1, 1))
        self.assertTrue(result["ok"])


class PassTests(unittest.TestCase):
    def run_main(self, cfg):
        import contextlib
        import io

        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(cfg))), \
                mock.patch.object(poll.time, "sleep", side_effect=AssertionError("slept")), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            poll.main()
        return json.loads(out.getvalue())

    def test_a_pass_scans_at_once_without_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state = empty_state()
            state.update(initialized_at="2026-01-01T00:00:00Z", last_poll_at=poll.to_iso(poll.utc_now()))
            poll.save_state(state_path, state)
            with mock.patch.object(poll, "scan", return_value=[]) as scan, \
                    mock.patch.object(poll, "supervisor_state", return_value={}):
                result = self.run_main({"state_file": str(state_path), "log_dir": tmp})
            scan.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertFalse(result["dispatch_ready"])
        self.assertNotIn("should_stop", result)

    @mock.patch.object(poll, "registered_runs", return_value={})
    @mock.patch.object(poll, "supervisor_state", return_value={})
    def test_cost_notices_reach_the_pass_summary_but_only_failures_queue(self, _supervisor, _runs):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = empty_state()
            state["baselines"]["demo::plan"] = [1.0] * 5
            poll.save_state(path, state)
            cfg = {"state_file": str(path), "log_dir": tmp, "catch_up": True,
                   "cost_outlier_factor": 3, "min_outlier_cost": 1, "baseline_samples": 5}
            cost = ("agent_completed", {"agent_name": "plan", "cost_usd": 9.0})
            write_log(Path(tmp), [cost, ("workflow_completed", {})])
            preview = self.run_main({**cfg, "dry_run": True})
            self.assertFalse(preview["dispatch_ready"])
            self.assertEqual(poll.load_state(path), state)
            result = self.run_main(cfg)
            self.assertFalse(result["dispatch_ready"])
            self.assertEqual(result["health"]["status"], "ok")
            self.assertIn("demo / plan (run abcd1234): $9.00 vs $1.00 median", result["summary"])
            [notice] = result["new_findings"]
            self.assertEqual((notice["status"], notice["run_id"], notice["cost_usd"],
                              notice["median_usd"], notice["samples"]), ("reported", "abcd1234", 9, 1, 5))
            self.assertEqual(self.run_main(cfg)["new_findings"], [])

            write_log(Path(tmp), [cost, *FAILED], name="second.events.jsonl")
            result = self.run_main(cfg)
            self.assertTrue(result["dispatch_ready"])
            self.assertEqual(result["queued"], 1)
            self.assertIn("Cost notice", result["summary"])
            saved = poll.load_state(path)
            [queued] = saved["queue"]
            self.assertEqual(saved["signatures"][queued]["kind"], "step_failed")
            self.assertEqual(saved["signatures"][notice["fingerprint"]]["count"], 2)

    def test_a_failed_scan_fails_the_pass_and_counts_the_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            poll.save_state(state_path, empty_state())
            with mock.patch.object(poll, "scan", side_effect=OSError("disk")):
                result = self.run_main({"state_file": str(state_path), "log_dir": tmp})
                saved = poll.load_state(state_path)
        self.assertFalse(result["ok"])
        self.assertIn("disk", result["error"])
        self.assertEqual(saved["consecutive_errors"], 1)

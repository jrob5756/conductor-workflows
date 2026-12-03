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
from common import empty_state  # noqa: E402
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
        from common import to_iso, utc_now
        from datetime import timedelta

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"last_poll_at": to_iso(utc_now()), "watch": ["inbox-monitor"]}))
            self.assertTrue(leak_check.handed_to_supervisor("inbox-monitor", path=path))
            self.assertFalse(leak_check.handed_to_supervisor("ship", path=path))
            stale = utc_now() + timedelta(hours=2)
            self.assertFalse(leak_check.handed_to_supervisor("inbox-monitor", path=path, now=stale))
            self.assertFalse(leak_check.handed_to_supervisor("inbox-monitor", path=Path(tmp) / "missing.json"))

    def test_backlog_is_reported_as_degraded_health(self):
        self.assertEqual(poll.health(3)["status"], "ok")
        self.assertEqual(poll.health(poll.BACKLOG_WARNING + 1)["status"], "degraded")

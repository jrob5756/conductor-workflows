import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "wait_for_ci.py"
SPEC = importlib.util.spec_from_file_location("ship_wait_for_ci_test_module", SCRIPT)
wait_for_ci = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wait_for_ci)

HEAD = "a" * 40
STARTED = {"ok": True, "error": "", "findings": [], "summary": "Already running: CI"}


def finding(title):
    return {"severity": "BLOCKING", "title": title, "body": "Test (windows): failure", "suggestion": "fix"}


class WaitForCiTests(unittest.TestCase):
    def run_with(self, waited, started=STARTED):
        with patch.object(wait_for_ci, "current_head", return_value=HEAD), \
                patch.object(wait_for_ci.ci, "start", return_value=started) as start, \
                patch.object(wait_for_ci.ci, "wait", return_value=waited) as wait:
            out = wait_for_ci.main(["o/r", "7", '["license/cla"]'])
        return out, start, wait

    def test_passing_ci_pins_the_head_it_waited_on(self):
        out, start, wait = self.run_with({"ok": True, "error": "", "findings": [], "summary": "CI verified."})
        self.assertTrue(out["passed"])
        self.assertEqual(out["head_sha"], HEAD)
        start.assert_called_once_with("o/r", "7", HEAD)
        self.assertEqual(wait.call_args.kwargs["ignored_checks"], ["license/cla"])

    def test_failed_or_timed_out_ci_does_not_pass(self):
        for title in ("PR CI did not pass", "CI verification timed out"):
            with self.subTest(title=title):
                out, _, _ = self.run_with({"ok": True, "error": "", "findings": [finding(title)], "summary": title})
                self.assertFalse(out["passed"])
                self.assertEqual(out["findings"][0]["title"], title)

    def test_start_failure_skips_waiting(self):
        started = {"ok": False, "error": "HTTP 403", "findings": [finding("Could not rerun PR CI")], "summary": "x"}
        out, _, wait = self.run_with({}, started=started)
        wait.assert_not_called()
        self.assertFalse(out["passed"] or out["ok"])
        self.assertEqual(out["error"], "HTTP 403")

    def test_malformed_ignored_checks_is_reported_not_raised(self):
        out = wait_for_ci.main(["o/r", "7", "not json"])
        self.assertFalse(out["passed"])
        self.assertIn("ignored_checks", out["error"])


if __name__ == "__main__":
    unittest.main()

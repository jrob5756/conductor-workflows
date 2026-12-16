import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

import yaml

HERE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("conductor_release_ci_test_module", HERE / "scripts" / "release_ci.py")
release_ci = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release_ci)

HEAD = "a" * 40
ARGV = ["o/r", "7", '["license/cla"]']


def waited(*titles, ok=True):
    findings = [{"severity": "BLOCKING", "title": t, "body": "Test (ubuntu): failure", "suggestion": "fix"}
                for t in titles]
    return {"ok": ok, "passed": ok and not findings, "error": "", "head_sha": HEAD,
            "summary": "; ".join(titles) or "CI verified.", "findings": findings, "start_summary": ""}


class ReleaseCiTests(unittest.TestCase):
    def run_with(self, *results):
        with patch.object(release_ci.wait_for_ci, "main", side_effect=list(results)) as main:
            out = release_ci.main(ARGV)
        return out, main

    def test_a_flaky_failure_is_rerun_once_and_then_passes(self):
        out, main = self.run_with(waited("PR CI did not pass"), waited())
        self.assertEqual(main.call_count, 2)
        main.assert_called_with(ARGV)
        self.assertTrue(out["passed"])
        self.assertEqual(out["head_sha"], HEAD)
        self.assertIn("Re-ran failed CI once", out["summary"])

    def test_a_second_failure_fails_the_pass(self):
        out, main = self.run_with(waited("PR CI did not pass"), waited("PR CI did not pass"))
        self.assertEqual(main.call_count, 2)
        self.assertFalse(out["passed"])
        self.assertIn("Re-ran failed CI once", out["summary"])

    def test_passing_ci_is_not_rerun(self):
        out, main = self.run_with(waited())
        self.assertEqual(main.call_count, 1)
        self.assertTrue(out["passed"])

    def test_other_failures_are_not_rerun(self):
        for result in (waited("CI verification timed out"), waited("PR check did not pass"),
                       waited("PR CI did not pass", "PR check did not pass"), waited("Could not rerun PR CI", ok=False)):
            with self.subTest(findings=[f["title"] for f in result["findings"]]):
                out, main = self.run_with(result)
                self.assertEqual(main.call_count, 1)
                self.assertFalse(out["passed"])

    def test_the_workflow_waits_through_release_ci(self):
        agents = {a["name"]: a for a in yaml.safe_load((HERE / "workflow.yaml").read_text())["agents"]}
        self.assertEqual(agents["ci_wait"]["args"][0], "{{ workflow.dir }}/scripts/release_ci.py")
        # Two full waits (start + 30-minute wait each) fit in the step timeout.
        self.assertGreaterEqual(agents["ci_wait"]["timeout"], 2 * (240 + 1800))


if __name__ == "__main__":
    unittest.main()

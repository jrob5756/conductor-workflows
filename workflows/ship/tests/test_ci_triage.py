import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_triage.py"
SPEC = importlib.util.spec_from_file_location("ship_ci_triage_test_module", SCRIPT)
ci_triage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ci_triage)

HEAD = "a" * 40
OTHER = "b" * 40


def run_finding(run_id, *job_ids, title="PR CI did not pass"):
    jobs = "; ".join(
        f"test {j}: completed/failure — https://github.com/o/r/actions/runs/{run_id}/job/{j}" for j in job_ids
    )
    return {"severity": "BLOCKING", "title": title,
            "body": f"CI #{run_id} attempt 1: completed/failure — https://github.com/o/r/actions/runs/{run_id}. {jobs}"}


def ci(*findings, head=HEAD, summary="PR CI did not pass: CI #1 attempt 1"):
    return {"ok": True, "passed": False, "head_sha": head, "summary": summary, "findings": list(findings)}


def fake_job(nwo, run_id, job_id, log="##[error]boom"):
    return {"run_id": run_id, "job_id": job_id, "name": f"test {job_id}", "conclusion": "failure",
            "failed_steps": ["Run tests"], "annotations": [], "log_tail": log}


def decision(value, ok=True, **probabilities):
    out = {"ok": ok, "error_kind": None if ok else "notEnabled", "model": "microsoft-decision-1-1"}
    if ok:
        out["cause"] = {"kind": "choice", "value": value, "probabilities": probabilities}
    return out


class LogTailTests(unittest.TestCase):
    def test_keeps_the_lines_before_the_last_error_and_drops_cleanup(self):
        log = "\n".join(
            [f"2026-12-04T10:00:{i:02d}.1234567Z setup line {i}" for i in range(100)]
            + ["2026-12-04T10:01:00.0000000Z \x1b[31mE   AssertionError: 2 != 3\x1b[0m",
               "2026-12-04T10:01:01.0000000Z ##[error]Process completed with exit code 1.",
               "2026-12-04T10:01:02.0000000Z Post job cleanup.",
               "2026-12-04T10:01:03.0000000Z Cleaning up orphan processes"]
        )
        tail = ci_triage.log_tail(log)
        self.assertIn("E   AssertionError: 2 != 3", tail)
        self.assertNotIn("\x1b[", tail)
        self.assertNotIn("2026-12-04T", tail)
        self.assertNotIn("orphan", tail)
        self.assertLessEqual(len(tail.splitlines()), ci_triage.LOG_TAIL_LINES)

    def test_without_an_error_marker_keeps_the_end_and_caps_its_size(self):
        tail = ci_triage.log_tail("\n".join("x" * 500 for _ in range(200)))
        self.assertLessEqual(len(tail), ci_triage.LOG_TAIL_CHARS)


class GatherTests(unittest.TestCase):
    def gather(self, ci_output, previous=None, fetch=fake_job):
        return ci_triage.gather({"nwo": "o/r", "ci": ci_output, "change_summary": "Adds X",
                                 "files_changed": ["src/x.py"], "previous": previous or {}}, fetch=fetch)

    def test_first_failure_of_a_head_is_triaged_with_each_failed_job(self):
        out = self.gather(ci(run_finding(1, 11, 12)))
        self.assertTrue(out["triage"])
        self.assertEqual(out["seen_heads"], [HEAD])
        self.assertEqual([j["job_id"] for j in out["context"]["failed_jobs"]], ["11", "12"])
        self.assertEqual(out["context"]["change_summary"], "Adds X")

    def test_a_second_failure_on_the_same_head_goes_to_the_fixer(self):
        out = self.gather(ci(run_finding(1, 11)), previous={"seen_heads": [HEAD]})
        self.assertFalse(out["triage"])
        self.assertEqual(out["seen_heads"], [HEAD])
        fresh = self.gather(ci(run_finding(1, 11), head=OTHER), previous={"seen_heads": [HEAD]})
        self.assertTrue(fresh["triage"])
        self.assertEqual(fresh["seen_heads"], [HEAD, OTHER])

    def test_failures_a_rerun_cannot_fix_are_not_triaged(self):
        for other in ("PR check did not pass", "CI verification timed out", "Could not rerun PR CI"):
            with self.subTest(other=other):
                out = self.gather(ci(run_finding(1, 11), {"title": other, "body": "x"}))
                self.assertFalse(out["triage"])
                self.assertEqual(out["seen_heads"], [HEAD])

    def test_nothing_to_read_is_not_triaged(self):
        self.assertFalse(self.gather(ci({"title": "PR CI did not pass", "body": "no job urls"}))["triage"])
        unreadable = lambda *a: fake_job(*a, log="(log unavailable: HTTP 404)")
        self.assertFalse(self.gather(ci(run_finding(1, 11)), fetch=unreadable)["triage"])
        self.assertFalse(self.gather(ci(run_finding(1, 11), head=""))["triage"])

    def test_context_is_capped_well_under_the_request_limit(self):
        many = run_finding(1, *range(100, 120))
        big = lambda nwo, run_id, job_id: {
            **fake_job(nwo, run_id, job_id), "log_tail": "y" * ci_triage.LOG_TAIL_CHARS,
            "annotations": ["error: " + "z" * ci_triage.ANNOTATION_CHARS] * ci_triage.MAX_ANNOTATIONS}
        out = self.gather(ci(many), fetch=big)
        self.assertEqual(len(out["context"]["failed_jobs"]), ci_triage.MAX_JOBS)
        self.assertEqual(out["context"]["failed_jobs_not_shown"], 20 - ci_triage.MAX_JOBS)
        self.assertLess(len(json.dumps(out["context"])), 64 * 1024)

    def test_job_details_reads_the_job_annotations_and_log(self):
        responses = {
            "repos/o/r/actions/jobs/11": json.dumps({"name": "test (ubuntu)", "conclusion": "failure",
                                                     "steps": [{"name": "Checkout", "conclusion": "success"},
                                                               {"name": "Run tests", "conclusion": "failure"}]}),
            "repos/o/r/check-runs/11/annotations": json.dumps(
                [{"annotation_level": "failure", "message": "The runner has received a shutdown signal."}]),
        }
        with patch.object(ci_triage, "gh", side_effect=lambda args: (0, responses[args[1]])
                          if args[1] in responses else (1, "HTTP 410: gone")):
            job = ci_triage.job_details("o/r", "1", "11")
        self.assertEqual(job["failed_steps"], ["Run tests"])
        self.assertIn("shutdown signal", job["annotations"][0])
        self.assertTrue(job["log_tail"].startswith("(log unavailable"))

    def test_job_details_retries_the_log_without_a_flag_older_gh_lacks(self):
        def gh(args):
            if args[1].endswith("/logs"):
                return (1, "unknown flag: --allow-escape-sequences") if len(args) > 2 else (0, "##[error]boom")
            return 1, "HTTP 404"
        with patch.object(ci_triage, "gh", side_effect=gh):
            self.assertEqual(ci_triage.job_details("o/r", "1", "11")["log_tail"], "##[error]boom")


class ApplyTests(unittest.TestCase):
    def apply(self, answer, previous=None, gathered_head=HEAD, ci_head=HEAD):
        return ci_triage.apply({
            "ci": ci(head=ci_head), "decision": answer, "decision_model": "microsoft-decision-1-1",
            "gathered": {"triage": True, "head_sha": gathered_head}, "previous": previous or {},
        })

    def test_a_sure_flaky_or_infrastructure_verdict_reruns_once_and_is_counted(self):
        for answer in (decision("flaky", flaky=0.9, change=0.05, infrastructure=0.03, unclear=0.02),
                       decision("infrastructure", infrastructure=0.5, flaky=0.4, change=0.05, unclear=0.05)):
            with self.subTest(answer=answer["cause"]["value"]):
                out = self.apply(answer, previous={"reruns": 1, "rerun_heads": [OTHER]})
                self.assertTrue(out["rerun"])
                self.assertEqual(out["reruns"], 2)
                self.assertEqual(out["rerun_heads"], [OTHER, HEAD])
                self.assertEqual(out["history"][-1]["action"], "rerun")
                self.assertEqual(out["hint"], "")

    def test_an_unsure_or_change_verdict_goes_to_the_fixer_with_a_hint(self):
        for answer in (decision("flaky", flaky=0.6, change=0.3, infrastructure=0.05, unclear=0.05),
                       decision("change", change=0.95, flaky=0.03, infrastructure=0.01, unclear=0.01),
                       decision("unclear", unclear=0.5, flaky=0.3, infrastructure=0.1, change=0.1)):
            with self.subTest(answer=answer["cause"]["value"]):
                out = self.apply(answer)
                self.assertFalse(out["rerun"])
                self.assertEqual(out["reruns"], 0)
                self.assertIn("check it yourself", out["hint"])
                self.assertEqual(out["history"][-1]["action"], "ci_fixer")

    def test_a_failed_decision_goes_to_the_fixer_without_a_hint(self):
        out = self.apply(decision("", ok=False))
        self.assertFalse(out["rerun"])
        self.assertEqual(out["hint"], "")
        self.assertIn("notEnabled", out["reason"])

    def test_a_head_already_rerun_on_such_a_verdict_is_not_rerun_again(self):
        out = self.apply(decision("flaky", flaky=0.99, change=0.01, infrastructure=0.0, unclear=0.0),
                         previous={"reruns": 1, "rerun_heads": [HEAD]})
        self.assertFalse(out["rerun"])
        self.assertEqual(out["reruns"], 1)

    def test_a_triage_of_another_head_is_never_acted_on(self):
        out = self.apply(decision("flaky", flaky=0.99, change=0.01, infrastructure=0.0, unclear=0.0),
                         gathered_head=OTHER)
        self.assertFalse(out["rerun"])
        self.assertEqual(out["hint"], "")

    def test_malformed_input_keeps_the_output_shape(self):
        for mode in ("gather", "apply"):
            out = ci_triage.main([mode], "not json")
            self.assertFalse(out.get("triage") or out.get("rerun"))
            self.assertIn("Malformed input", out["reason"])
        self.assertEqual(ci_triage.main(["apply"], "[]")["reruns"], 0)


if __name__ == "__main__":
    unittest.main()

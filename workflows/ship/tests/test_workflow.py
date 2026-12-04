from pathlib import Path
import unittest

from jinja2 import Environment
import yaml


WORKFLOW = yaml.safe_load((Path(__file__).resolve().parents[1] / "workflow.yaml").read_text())
AGENTS = {agent["name"]: agent for agent in WORKFLOW["agents"]}


def first_route(step, output, autopilot=False, resolver_round=None, reviewed=True,
                fix_round=None, max_ci_fix_rounds=2):
    context = {"output": output, "workflow": {"input": {
        "autopilot": autopilot, "max_autopilot_rounds": 2, "max_conflict_rounds": 2,
        "max_ci_fix_rounds": max_ci_fix_rounds}}}
    if resolver_round is not None:
        context["conflict_resolver"] = {"output": {"round": resolver_round}}
    if fix_round is not None:
        context["ci_fixer"] = {"output": {"round": fix_round}}
    if reviewed:
        context["review"] = {"output": {"merge_readiness": "ready"}}
    for route in AGENTS[step]["routes"]:
        when = route.get("when")
        if when is None or Environment().from_string(when).render(**context).strip() == "True":
            return route["to"]
    raise AssertionError(f"no route matched for {output}")


class MergeRoutingTests(unittest.TestCase):
    def test_merge_runs_the_script_without_the_skill(self):
        step = AGENTS["merge"]
        self.assertEqual(step["type"], "script")
        self.assertNotIn("plugins", step)
        self.assertTrue(step["args"][0].endswith("/scripts/merge.py"))

    def test_successful_merge_ends_the_run(self):
        self.assertEqual(first_route("merge", {"merged": True, "blocked_by_conflicts": False}), "$end")

    def test_unmerged_without_conflicts_fails_the_run(self):
        for autopilot in (False, True):
            with self.subTest(autopilot=autopilot):
                route = first_route("merge", {"merged": False, "blocked_by_conflicts": False}, autopilot)
                self.assertEqual(route, "merge_failed")
        self.assertEqual(AGENTS["merge_failed"]["type"], "terminate")
        self.assertEqual(AGENTS["merge_failed"]["status"], "failed")

    def test_conflicts_at_merge_time_are_checked_again(self):
        blocked = {"merged": False, "blocked_by_conflicts": True}
        for autopilot in (False, True):
            self.assertEqual(first_route("merge", blocked, autopilot), "conflict_check")


class ConflictRoutingTests(unittest.TestCase):
    def test_conflicts_are_resolved_automatically_until_the_budget_is_spent(self):
        conflicting = {"conflicting": True}
        for autopilot in (False, True):
            with self.subTest(autopilot=autopilot):
                self.assertEqual(first_route("conflict_check", conflicting, autopilot), "conflict_resolver")
                self.assertEqual(first_route("conflict_check", conflicting, autopilot, resolver_round=1),
                                 "conflict_resolver")
        self.assertEqual(first_route("conflict_check", conflicting, resolver_round=2), "merge_conflicts")
        self.assertEqual(first_route("conflict_check", conflicting, True, resolver_round=2), "merge_blocked")

    def test_the_draft_pr_is_checked_before_the_review(self):
        routes = [r["to"] for r in AGENTS["ship_draft"]["routes"]]
        self.assertEqual(routes, ["conflict_check"])
        self.assertEqual(first_route("conflict_check", {"conflicting": False}, reviewed=False), "review")
        self.assertEqual(first_route("conflict_check", {"conflicting": True}, reviewed=False), "conflict_resolver")

    def test_once_reviewed_a_clean_branch_goes_on_to_ci(self):
        self.assertEqual(first_route("conflict_check", {"conflicting": False}), "ci_wait")
        self.assertEqual(first_route("conflict_check", {"conflicting": False}, resolver_round=5), "ci_wait")

    def test_every_resolution_is_checked_again_before_ci(self):
        for resolved in (True, False):
            self.assertEqual(first_route("conflict_resolver", {"resolved": resolved}), "conflict_check")
        options = {o["value"]: o["route"] for o in AGENTS["merge_conflicts"]["options"]}
        self.assertEqual(options, {"resolve": "conflict_resolver", "stop": "stopped"})


class CiWaitRoutingTests(unittest.TestCase):
    def test_publish_checks_for_conflicts_before_any_ci_wait_or_merge(self):
        for autopilot in (False, True):
            with self.subTest(autopilot=autopilot):
                context = {
                    "output": {}, "workflow": {"input": {"autopilot": autopilot}},
                    "review": {"output": {"merge_readiness": "ready"}},
                }
                routes = [r for r in AGENTS["publish"]["routes"]
                          if r.get("when") is None
                          or Environment().from_string(r["when"]).render(**context).strip() == "True"]
                self.assertEqual(routes[0]["to"], "conflict_check")
        self.assertNotIn("merge", [r["to"] for r in AGENTS["publish"]["routes"]])

    def test_ci_result_gates_the_merge(self):
        self.assertEqual(first_route("ci_wait", {"ok": True, "passed": True}), "merge_gate")
        self.assertEqual(first_route("ci_wait", {"ok": True, "passed": True}, autopilot=True), "merge")
        self.assertEqual(AGENTS["ci_failed"]["status"], "failed")
        options = {o["value"]: o["route"] for o in AGENTS["ci_failed_gate"]["options"]}
        self.assertEqual(options, {"fix": "ci_fixer", "retry": "ci_wait", "merge": "merge", "stop": "stopped"})

    def test_failed_ci_is_fixed_automatically_until_the_budget_is_spent(self):
        failed = {"ok": True, "passed": False}
        for autopilot in (False, True):
            with self.subTest(autopilot=autopilot):
                self.assertEqual(first_route("ci_wait", failed, autopilot), "ci_fixer")
                self.assertEqual(first_route("ci_wait", failed, autopilot, fix_round=1), "ci_fixer")
        self.assertEqual(first_route("ci_wait", failed, fix_round=2), "ci_failed_gate")
        self.assertEqual(first_route("ci_wait", failed, True, fix_round=2), "ci_failed")

    def test_a_zero_budget_always_asks(self):
        failed = {"ok": True, "passed": False}
        self.assertEqual(first_route("ci_wait", failed, max_ci_fix_rounds=0), "ci_failed_gate")
        self.assertEqual(first_route("ci_wait", failed, True, max_ci_fix_rounds=0), "ci_failed")

    def test_ci_that_could_not_be_verified_is_not_sent_to_the_fixer(self):
        unverified = {"ok": False, "passed": False, "error": "HTTP 401"}
        self.assertEqual(first_route("ci_wait", unverified), "ci_failed_gate")
        self.assertEqual(first_route("ci_wait", unverified, autopilot=True), "ci_failed")

    def test_a_pushed_ci_fix_is_checked_for_conflicts_then_waited_on_again(self):
        for autopilot in (False, True):
            self.assertEqual(first_route("ci_fixer", {"pushed": True, "retry_ci": False}, autopilot),
                             "conflict_check")
        self.assertEqual(first_route("conflict_check", {"conflicting": False}), "ci_wait")

    def test_a_flaky_failure_is_re_run(self):
        for autopilot in (False, True):
            self.assertEqual(first_route("ci_fixer", {"pushed": False, "retry_ci": True}, autopilot),
                             "ci_wait")

    def test_a_ci_fix_that_could_not_help_stops_for_a_human_or_fails_autopilot(self):
        stuck = {"pushed": False, "retry_ci": False}
        self.assertEqual(first_route("ci_fixer", stuck), "ci_failed_gate")
        self.assertEqual(first_route("ci_fixer", stuck, autopilot=True), "ci_failed")

    def test_merge_is_pinned_to_the_ci_verified_head(self):
        self.assertEqual(AGENTS["merge"]["args"][-1], "{{ ci_wait.output.head_sha }}")


if __name__ == "__main__":
    unittest.main()

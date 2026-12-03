from pathlib import Path
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / "workflow.yaml"


class WorkflowRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        cls.agents = {agent["name"]: agent for agent in cls.document["agents"]}
        cls.jinja = Environment(undefined=StrictUndefined)

    def route(self, name, output, **context):
        for route in self.agents[name]["routes"]:
            condition = route.get("when")
            if condition is None or self.jinja.from_string(condition).render(
                output=output, **context
            ).strip() == "True":
                return route["to"]
        self.fail(f"No matching route for {name}")

    def test_poll_analyzes_queued_problems_before_stopping(self):
        self.assertEqual(self.route("poll", {"ok": True, "queued": 2, "should_stop": True}), "prepare")
        self.assertEqual(self.route("poll", {"ok": True, "queued": 0, "should_stop": True}), "$end")
        self.assertEqual(self.route("poll", {"ok": True, "queued": 0, "should_stop": False}), "poll")
        self.assertEqual(self.route("poll", {"ok": False, "consecutive_errors": 1}), "poll")
        self.assertEqual(self.route("poll", {"ok": False, "consecutive_errors": 5}), "poll_failed")

    def test_only_fileable_verdicts_reach_the_leak_check(self):
        for verdict in ("engine", "workflow"):
            self.assertEqual(self.route("analyst", {"verdict": verdict}), "leak_check")
        for verdict in ("environment", "noise", "unsure"):
            self.assertEqual(self.route("analyst", {"verdict": verdict}), "dismiss_case")

    def test_a_draft_reaches_github_only_through_the_gate_or_autopilot(self):
        base = {"retry": False, "blocked": False, "auto_file": False, "auto_skip": False}
        self.assertEqual(self.route("leak_check", {**base, "retry": True}), "analyst")
        self.assertEqual(self.route("leak_check", {**base, "blocked": True}), "prepare")
        self.assertEqual(self.route("leak_check", {**base, "auto_file": True}), "file_issue")
        self.assertEqual(self.route("leak_check", {**base, "auto_skip": True}), "close_case")
        self.assertEqual(self.route("leak_check", base), "issue_gate")
        routes_to_file = {a for a, spec in self.agents.items()
                          if any(r["to"] == "file_issue" for r in spec.get("routes", []))}
        gate_routes = {o["route"] for o in self.agents["issue_gate"]["options"]}
        self.assertEqual(routes_to_file, {"leak_check"})
        self.assertIn("file_issue", gate_routes)

    def test_every_case_outcome_returns_to_the_queue(self):
        for name in ("dismiss_case", "file_issue", "close_case"):
            self.assertEqual(self.agents[name]["routes"], [{"to": "prepare"}])
        self.assertEqual(self.route("prepare", {"has_case": False}), "poll")
        self.assertEqual(self.route("prepare", {"has_case": True}), "analyst")

    def test_poll_waits_in_script_so_idle_cycles_cost_one_iteration(self):
        self.assertNotIn("wait", {agent.get("type") for agent in self.agents.values()})
        self.assertGreater(self.agents["poll"]["timeout"], 86400)


if __name__ == "__main__":
    unittest.main()

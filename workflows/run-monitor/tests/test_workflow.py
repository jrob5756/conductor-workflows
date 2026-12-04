from pathlib import Path
import re
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    document = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    return document, {agent["name"]: agent for agent in document["agents"]}


class Routing:
    jinja = Environment(undefined=StrictUndefined)

    def route(self, name, output, **context):
        for route in self.agents[name]["routes"]:
            condition = route.get("when")
            if condition is None or self.jinja.from_string(condition).render(
                output=output, **context
            ).strip() == "True":
                return route["to"]
        self.fail(f"No matching route for {name}")


class MonitorRoutingTests(Routing, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document, cls.agents = load("workflow.yaml")

    def test_poll_hands_off_queued_problems_before_stopping(self):
        self.assertEqual(self.route("poll", {"ok": True, "dispatch_ready": True, "should_stop": True}), "pick")
        self.assertEqual(self.route("poll", {"ok": True, "dispatch_ready": False, "should_stop": True}), "$end")
        self.assertEqual(self.route("poll", {"ok": True, "dispatch_ready": False, "should_stop": False}), "poll")
        self.assertEqual(self.route("poll", {"ok": False, "consecutive_errors": 1}), "poll")
        self.assertEqual(self.route("poll", {"ok": False, "consecutive_errors": 5}), "poll_failed")

    def test_the_monitor_never_waits_on_a_model_or_a_human(self):
        self.assertEqual({a.get("type") for a in self.agents.values()}, {"script", "terminate"})
        self.assertEqual(self.agents["dispatch"]["routes"], [{"to": "poll"}])
        classify = {group["name"]: group for group in self.document["for_each"]}["classify"]
        self.assertEqual(classify["agent"]["type"], "decision", "sessionless, about a second per case")
        self.assertLessEqual(classify["agent"]["timeout_ms"], 30000)

    def test_dispatch_reads_classify_only_when_pick_asked_it(self):
        self.assertEqual(self.route("pick", {"triage": [{"fp": "a"}]}), "classify")
        self.assertEqual(self.route("pick", {"triage": []}), "dispatch")
        expression = re.search(r'"answers": (.*?)\n', self.agents["dispatch"]["stdin"]).group(1)
        render = self.jinja.from_string("{{ " + expression + " | tojson }}")
        stale = {"outputs": {"old": {"ok": True}}}
        self.assertEqual(render.render(pick={"output": {"triage": []}}, classify=stale), "{}")
        self.assertIn("old", render.render(pick={"output": {"triage": [{"fp": "old"}]}}, classify=stale))

    def test_poll_waits_in_script_so_idle_cycles_cost_one_iteration(self):
        self.assertNotIn("wait", {agent.get("type") for agent in self.agents.values()})
        self.assertGreater(self.agents["poll"]["timeout"], 86400)


class IssueRoutingTests(Routing, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document, cls.agents = load("issue.yaml")

    def test_a_closed_case_ends_the_run_before_any_model(self):
        self.assertEqual(self.route("prepare", {"has_case": False}), "$end")
        self.assertEqual(self.route("prepare", {"has_case": True}), "analyst")

    def test_only_fileable_verdicts_reach_the_leak_check(self):
        own = {"output": {"handed_over": False}}
        for verdict in ("engine", "workflow"):
            self.assertEqual(self.route("analyst", {"verdict": verdict}, prepare=own), "leak_check")
        for verdict in ("environment", "noise", "unsure"):
            self.assertEqual(self.route("analyst", {"verdict": verdict}, prepare=own), "dismiss_case")

    def test_an_engine_bug_a_supervisor_handed_over_always_reaches_the_gate_path(self):
        for verdict in ("environment", "noise"):
            self.assertEqual(self.route("analyst", {"verdict": verdict}, prepare={"output": {"handed_over": True}}),
                             "leak_check")

    def test_a_draft_reaches_github_only_through_the_gate_or_autopilot(self):
        base = {"retry": False, "blocked": False, "auto_file": False, "auto_skip": False}
        self.assertEqual(self.route("leak_check", {**base, "retry": True}), "analyst")
        self.assertEqual(self.route("leak_check", {**base, "blocked": True}), "$end")
        self.assertEqual(self.route("leak_check", {**base, "auto_file": True}), "file_issue")
        self.assertEqual(self.route("leak_check", {**base, "auto_skip": True}), "close_case")
        self.assertEqual(self.route("leak_check", base), "issue_gate")
        routes_to_file = {a for a, spec in self.agents.items()
                          if any(r["to"] == "file_issue" for r in spec.get("routes", []))}
        gate_routes = {o["route"] for o in self.agents["issue_gate"]["options"]}
        self.assertEqual(routes_to_file, {"leak_check"})
        self.assertEqual(gate_routes, {"file_issue", "revise_case", "close_case"})

    def test_every_case_outcome_ends_the_run(self):
        for name in ("dismiss_case", "file_issue", "close_case"):
            self.assertEqual(self.agents[name]["routes"], [{"to": "$end"}])
        self.assertEqual(self.agents["revise_case"]["routes"], [{"to": "analyst"}])

    def test_analyst_templates_render_from_inputs_alone(self):
        analyst = self.agents["analyst"]
        context = {
            "workflow": {"input": {"engine_dir": "/e", "registry_root": "/r", "conductor_version": "1",
                                   "engine_repo": "o/e", "workflows_repo": "o/w"}},
            "prepare": {"output": {"fingerprint": "fp", "bundle": "b", "public_workflow": True, "workflow_path": "w/x.yaml",
                                   "case_id": "c"}},
        }
        for field in ("system_prompt", "prompt"):
            self.jinja.from_string(analyst[field]).render(**context)
        self.assertFalse([ref for ref in analyst["input"] if ref.startswith("bootstrap.")])


if __name__ == "__main__":
    unittest.main()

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

    def test_a_pass_hands_off_queued_problems_then_ends(self):
        self.assertEqual(self.route("poll", {"ok": True, "dispatch_ready": True}), "pick")
        self.assertEqual(self.route("poll", {"ok": True, "dispatch_ready": False}), "$end")
        self.assertEqual(self.route("poll", {"ok": False, "consecutive_errors": 1}), "poll_failed")
        self.assertEqual(self.agents["poll_failed"]["status"], "failed")

    def test_the_monitor_never_waits_on_a_model_or_a_human(self):
        self.assertEqual({a.get("type") for a in self.agents.values()}, {"script", "terminate"})
        self.assertEqual(self.agents["dispatch"]["routes"], [{"to": "$end"}])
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

    def test_each_run_is_one_pass_scheduled_by_the_service(self):
        """conductor-service schedules passes, so nothing loops back or waits."""
        self.assertNotIn("wait", {agent.get("type") for agent in self.agents.values()})
        loops = [(a["name"], r["to"]) for a in self.agents.values() for r in a.get("routes", [])
                 if r["to"] in ("bootstrap", "poll")]
        self.assertEqual(loops, [("bootstrap", "poll")])
        self.assertLess(self.agents["poll"]["timeout"], 3600)
        self.assertNotIn("schedule", self.document["workflow"]["input"])
        self.assertNotIn("max_polls", self.document["workflow"]["input"])
        self.assertLessEqual(self.document["workflow"]["limits"]["max_iterations"], 20)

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
        self.assertEqual(self.route("leak_check", {**base, "semantic": True, "auto_file": True}), "semantic_check")
        self.assertEqual(self.agents["semantic_check"]["routes"], [{"to": "semantic_verdict"}])
        self.assertEqual(self.route("semantic_verdict", {**base, "retry": True}), "analyst")
        self.assertEqual(self.route("semantic_verdict", {**base, "blocked": True}), "$end")
        self.assertEqual(self.route("semantic_verdict", {**base, "auto_file": True}), "file_issue")
        self.assertEqual(self.route("semantic_verdict", {**base, "auto_skip": True}), "close_case")
        self.assertEqual(self.route("semantic_verdict", base), "issue_gate")
        routes_to_file = {a for a, spec in self.agents.items()
                          if any(r["to"] == "file_issue" for r in spec.get("routes", []))}
        gate_routes = {o["route"] for o in self.agents["issue_gate"]["options"]}
        self.assertEqual(routes_to_file, {"leak_check", "semantic_verdict"})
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

    def test_the_semantic_check_sees_only_the_draft(self):
        semantic = self.agents["semantic_check"]
        self.assertEqual(semantic["type"], "decision")
        self.assertFalse([ref for ref in semantic["input"] if not ref.startswith(("workflow.input.", "analyst.output."))])
        self.assertEqual({ref for ref in semantic["input"] if ref.startswith("analyst.")},
                         {"analyst.output.title", "analyst.output.body"})
        self.assertLessEqual(semantic["timeout_ms"], 30000)

    def test_the_analyst_hears_only_the_latest_drafts_semantic_rejection(self):
        prompt = self.jinja.from_string(self.agents["analyst"]["prompt"])
        context = {
            "workflow": {"input": {"engine_dir": "", "registry_root": "", "conductor_version": "",
                                   "engine_repo": "o/e", "workflows_repo": "o/w"}},
            "prepare": {"output": {"fingerprint": "fp", "bundle": "b", "public_workflow": True, "case_id": "c"}},
        }
        flagged = {"output": {"case_id": "c", "attempt": 1, "flagged": True, "kind_text": "a customer"}}
        clean_check = {"output": {"case_id": "c", "attempt": 1, "clean": True}}
        fresh = prompt.render(**context, leak_check=clean_check, semantic_verdict=flagged)
        self.assertIn("likely reveals a customer", fresh)
        # Draft 2 then fails the pattern scan: only that rejection is relevant now.
        leaky_check = {"output": {"case_id": "c", "attempt": 2, "clean": False, "problems": [], "leaks": ["email address"]}}
        stale = prompt.render(**context, leak_check=leaky_check, semantic_verdict=flagged)
        self.assertNotIn("a customer", stale)
        self.assertIn("email address", stale)
        # Draft 2 passed and the reviewer asked for a revision.
        revised = prompt.render(**context, leak_check={"output": {**clean_check["output"], "attempt": 2}},
                                semantic_verdict=flagged, revise_case={"output": {"case_id": "c", "feedback": "shorter"}})
        self.assertNotIn("rejected", revised)
        self.assertIn("shorter", revised)

    def test_the_gate_shows_the_semantic_check(self):
        gate = self.jinja.from_string(self.agents["issue_gate"]["prompt"])
        context = {
            "prepare": {"output": {"kind": "step_failed", "workflow_label": "w", "occurrences": 1, "bundle": "b"}},
            "analyst": {"output": {"verdict": "engine", "confidence": "high", "reason": "r", "title": "t", "body": "b"}},
            "leak_check": {"output": {"action": "create", "target_repo": "o/e", "attempt": 2}},
        }
        ran = gate.render(**context, semantic_verdict={"output": {"attempt": 2, "label": "clear (2%)"}})
        self.assertIn("Semantic leak check: clear (2%)", ran)
        self.assertIn("Semantic leak check: off", gate.render(**context))
        self.assertIn("Semantic leak check: off",
                      gate.render(**context, semantic_verdict={"output": {"attempt": 1, "label": "clear (2%)"}}))


if __name__ == "__main__":
    unittest.main()

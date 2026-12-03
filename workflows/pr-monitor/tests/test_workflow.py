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

    def test_bootstrap_routes_auth_and_errors(self):
        self.assertEqual(self.route("bootstrap", {"ok": True, "auth_error": False}), "poll")
        self.assertEqual(self.route("bootstrap", {"ok": False, "auth_error": True}), "authentication_gate")
        self.assertEqual(self.route("bootstrap", {"ok": False, "auth_error": False}), "bootstrap_failed")

    def test_poll_routes_ready_idle_transient_auth_and_stop(self):
        self.assertEqual(
            self.route("poll", {"ok": False, "auth_error": True, "consecutive_errors": 0}),
            "authentication_gate",
        )
        self.assertEqual(
            self.route("poll", {"ok": False, "auth_error": False, "consecutive_errors": 1}),
            "poll",
        )
        self.assertEqual(
            self.route("poll", {"ok": False, "auth_error": False, "consecutive_errors": 5}),
            "poll_failed",
        )
        self.assertEqual(
            self.route("poll", {"ok": True, "auth_error": False, "ready_prs": [{"number": 1}], "should_stop": False}),
            "spawn",
        )
        # Even if max_polls is reached, ready PRs on the final poll still route to spawn first
        self.assertEqual(
            self.route("poll", {"ok": True, "auth_error": False, "ready_prs": [{"number": 1}], "should_stop": True}),
            "spawn",
        )
        self.assertEqual(
            self.route("poll", {"ok": True, "auth_error": False, "ready_prs": [], "should_stop": True}),
            "$end",
        )
        self.assertEqual(
            self.route("poll", {"ok": True, "auth_error": False, "ready_prs": [], "should_stop": False}),
            "poll",
        )

    def test_spawn_routes_back_to_poll_which_waits_in_script(self):
        self.assertEqual(self.route("spawn", {"ok": True, "should_stop": False}), "poll")
        self.assertEqual(self.route("spawn", {"ok": True, "should_stop": True}), "$end")
        self.assertNotIn("wait", {agent.get("type") for agent in self.agents.values()})
        self.assertIn('"poll_interval_seconds": bootstrap.output.poll_interval_seconds', self.agents["poll"]["stdin"])
        self.assertGreater(self.agents["poll"]["timeout"], 86400)

    def test_poll_uses_pinned_github_identity_and_spawn_does_not_leak_tokens(self):
        self.assertEqual(
            self.agents["poll"]["args"][:4],
            [
                "{{ workflow.dir }}/scripts/github_auth.py",
                "{{ bootstrap.output.host }}",
                "{{ bootstrap.output.gh_user }}",
                "{{ bootstrap.output.auth_source }}",
            ],
        )
        # Spawn must not wrap conductor run in github_auth.py so pr-review runs its own preflight
        self.assertEqual(self.agents["spawn"]["args"], ["{{ workflow.dir }}/scripts/spawn.py"])


if __name__ == "__main__":
    unittest.main()

from pathlib import Path
import unittest

from jinja2 import Environment, StrictUndefined
import yaml

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    document = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    return document, {agent["name"]: agent for agent in document["agents"]}


class MonitorRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document, cls.agents = load("monitor.yaml")
        cls.jinja = Environment(undefined=StrictUndefined)

    def route(self, name, output):
        for route in self.agents[name]["routes"]:
            condition = route.get("when")
            if condition is None or self.jinja.from_string(condition).render(output=output).strip() == "True":
                return route["to"]
        self.fail(f"No matching route for {name}")

    def test_poll_gates_settled_threads_before_dispatching_or_stopping(self):
        base = {"ok": True, "gate_batch": [], "research_ready": 0, "should_stop": False}
        self.assertEqual(self.route("poll", base), "poll")
        self.assertEqual(self.route("poll", {**base, "gate_batch": [{"key": "k"}], "should_stop": True}), "gate")
        self.assertEqual(self.route("poll", {**base, "research_ready": 1}), "dispatch")
        self.assertEqual(self.route("poll", {**base, "research_ready": 1, "should_stop": True}), "$end")
        self.assertEqual(self.route("poll", {"ok": False, "consecutive_errors": 1}), "poll")
        self.assertEqual(self.route("poll", {"ok": False, "consecutive_errors": 5}), "poll_failed")

    def test_gate_has_no_tools_and_only_dispatch_follows_it(self):
        self.assertEqual(self.agents["gate"]["tools"], [])
        self.assertEqual(self.agents["gate"]["routes"], [{"to": "dispatch"}])

    def test_poll_waits_in_script_so_idle_cycles_cost_one_iteration(self):
        self.assertNotIn("wait", {agent.get("type") for agent in self.agents.values()})
        self.assertGreater(self.agents["poll"]["timeout"], 86400)


class AnswerSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document, cls.agents = load("answer.yaml")

    def test_researcher_is_read_only(self):
        tools = self.agents["researcher"]["tools"]
        self.assertTrue(set(tools) <= set(self.document["tools"]))
        for forbidden in ("bash", "powershell", "edit", "create", "write"):
            self.assertNotIn(forbidden, tools)
        for tool in tools:
            name = tool.split("__", 1)[-1].lower()
            self.assertFalse(any(word in name for word in ("send", "reply", "update", "delete", "create", "write", "upsert", "action")),
                             tool)

    def test_mcp_servers_expose_only_listed_tools(self):
        servers = self.document["workflow"]["runtime"]["mcp_servers"]
        for name, server in servers.items():
            if name == "github":
                self.assertEqual(server["headers"]["X-MCP-Readonly"], "true")
                self.assertTrue(server["url"].endswith("/readonly"))
            else:
                self.assertNotIn("*", server["tools"], name)

    def test_every_path_ends_after_delivering_or_reporting(self):
        self.assertEqual([r["to"] for r in self.agents["prepare"]["routes"]], ["researcher", "report_failure"])
        self.assertEqual(self.agents["deliver"]["routes"], [{"to": "$end"}])
        self.assertEqual(self.agents["report_failure"]["routes"], [{"to": "$end"}])

    def test_researcher_templates_render_for_a_standalone_request(self):
        jinja = Environment(undefined=StrictUndefined)
        researcher = self.agents["researcher"]
        context = {
            "workflow": {"input": {"repos_dir": "~/src", "research_model": "m"}},
            "prepare": {"output": {"me": {"name": "Pat"}, "where": "a Teams 1:1 chat", "question": "q?",
                                   "context": "", "thread": {"sender": "Alex"}}},
        }
        for field in ("model", "system_prompt", "prompt"):
            jinja.from_string(researcher[field]).render(**context)
        names = {ref.split(".")[2] for ref in researcher["input"] if ref.startswith("workflow.input.")}
        self.assertIn("research_model", names, "a templated model must be declared in explicit context")


class GateTemplateTests(unittest.TestCase):
    def test_gate_templates_render(self):
        _, agents = load("monitor.yaml")
        gate = agents["gate"]
        jinja = Environment(undefined=StrictUndefined)
        context = {
            "workflow": {"input": {"gate_model": "small"}},
            "bootstrap": {"output": {"me": {"name": "Pat"}}},
            "poll": {"output": {"gate_batch": [{"key": "chat:x", "sender": "Alex", "kind": "direct", "where": "Alex",
                                                "message": "q?", "earlier": ""}],
                                "gate_examples": [{"message": "m", "gate_said": "skip", "user_wanted": "research"}]}},
        }
        for field in ("model", "system_prompt", "prompt"):
            jinja.from_string(gate[field]).render(**context)
        self.assertIn("workflow.input.gate_model", gate["input"])


if __name__ == "__main__":
    unittest.main()

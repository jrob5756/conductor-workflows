from pathlib import Path
import unittest

from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment
import yaml


class DocumentReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load((Path(__file__).resolve().parents[1] / "review.yaml").read_text())
        cls.agents = {agent["name"]: agent for agent in cls.document["agents"]}
        cls.jinja = NativeEnvironment(undefined=StrictUndefined)

    def route(self, approved, allow=False, **steps):
        context = {
            "workflow": {"input": {"allow_human_escalation": allow}},
            "output": {"approved": approved, "needs_human_escalation": True},
            **steps,
        }
        for route in self.agents["technical_reviewer"]["routes"]:
            if "when" not in route or self.jinja.from_string(route["when"]).render(**context):
                return route["to"]

    def test_blocked_review_skips_readability_with_typed_defaults(self):
        self.assertEqual(self.route(False), "$end")
        def render(field):
            return self.jinja.from_string(self.document["output"][field]).render()

        self.assertIs(render("readability_review_approved"), False)
        self.assertEqual(render("readability_review_blocking_issues"), [])
        self.assertEqual(render("readability_review_score"), 0)

    def test_escalation_requires_opt_in_and_cannot_repeat(self):
        self.assertEqual(self.route(True), "readability_reviewer")
        self.assertEqual(self.route(True, allow=True), "technical_escalation")
        self.assertEqual(self.route(True, allow=True, technical_escalation={}), "readability_reviewer")
        self.assertEqual(self.route(False, allow=True, technical_escalation={}), "$end")

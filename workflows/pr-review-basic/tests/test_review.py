import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from jinja2 import Environment, StrictUndefined
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import review


PATCH = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,3 +1,4 @@
 context
-old
+new
+++ another addition
 context
@@ -8 +9 @@
-before
+after
"""


class ReviewTests(unittest.TestCase):
    def test_preview_and_submission_use_the_same_content_and_only_added_lines(self):
        findings = [{"path": "a.py", "line": n, "body": f"Finding {n}"} for n in (1, 2, 3, 9)]
        draft = review.draft(PATCH, findings + [{"body": "General feedback"}])
        self.assertEqual([c["line"] for c in draft["comments"]], [2, 3, 9])
        self.assertIn("`a.py:1`: Finding 1", draft["body"])
        self.assertIn("General feedback", draft["body"])
        self.assertIn(draft["body"], draft["preview"])
        for item in draft["comments"]:
            self.assertIn(f"Inline: `a.py:{item['line']}`\n\n{item['body']}", draft["preview"])
        with patch.object(review, "query", return_value=self.pr()), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, '{"html_url":"review-url"}')) as post:
            self.assertEqual(review.publish("org/repo", "7", "base", "head", draft), "review-url")
        self.assertEqual(json.loads(post.call_args.kwargs["input"]), {
            "commit_id": "head", "event": "COMMENT", "body": draft["body"], "comments": draft["comments"],
        })

    @staticmethod
    def pr():
        return {"state": "open", "merged": False, "head": {"sha": "head"}, "base": {"sha": "base"}}

    def test_closed_merged_or_changed_pr_cannot_receive_the_preview(self):
        draft = review.draft(PATCH, [{"body": "A finding"}])
        for change in ({"state": "closed"}, {"merged": True}, {"head": {"sha": "new"}}, {"base": {"sha": "new"}}):
            with self.subTest(change=change), patch.object(review, "query", return_value={**self.pr(), **change}), \
                    patch.object(subprocess, "run") as post, self.assertRaisesRegex(ValueError, "nothing was posted"):
                review.publish("org/repo", "7", "base", "head", draft)
            post.assert_not_called()

    def test_incomplete_and_oversized_reviews_are_not_treated_as_clean(self):
        for findings in (None, [None], [{"body": " "}], [{"body": "x" * 50001}]):
            with self.assertRaises(ValueError):
                review.draft(PATCH, findings)
        self.assertEqual(review.draft(PATCH, [])["preview"], "")
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"x" * 120001)):
            with self.assertRaisesRegex(ValueError, "120,000"):
                review.read_patch("/tree", "base", "head")

    def test_ambiguous_publication_is_never_retried(self):
        with patch.object(review, "query", return_value=self.pr()), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 60)) as post, \
                self.assertRaisesRegex(ValueError, "not confirmed"):
            review.publish("org/repo", "7", "base", "head", review.draft(PATCH, [{"body": "Check this"}]))
        post.assert_called_once()

    def test_only_a_confirmed_complete_review_can_reach_publication(self):
        doc = yaml.safe_load((ROOT / "workflow.yaml").read_text())
        agents = {a["name"]: a for a in doc["agents"] + doc["parallel"]}
        env = Environment(undefined=StrictUndefined)

        def route(name, output, **ctx):
            for rule in agents[name]["routes"]:
                if "when" not in rule or env.from_string(rule["when"]).render(output=output, **ctx) == "True":
                    return rule["to"]
            self.fail("Missing route")

        self.assertEqual(route("reviews", {"errors": {"tests": "unavailable"}, "outputs": {}}), "cleanup")
        self.assertEqual(route("cleanup", {"ok": True}), "failed")
        for preview, target in (("", "clean"), ("Feedback", "confirm")):
            draft = {"output": {"ok": True, "preview": preview}}
            self.assertEqual(route("cleanup", {"ok": True}, draft=draft), target)
            self.assertEqual(route("cleanup", {"ok": False}, draft=draft), "failed")
        publishers = [(name, edge.get("value")) for name, agent in agents.items()
                      for edge in agent.get("routes", []) + agent.get("options", [])
                      if edge.get("to", edge.get("route")) == "publish"]
        self.assertEqual(publishers, [("confirm", "post")])
        self.assertEqual(agents["confirm"]["options"][0]["route"], "dismissed")

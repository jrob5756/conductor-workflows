import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import review_evidence as evidence


class RoutingTests(unittest.TestCase):
    def test_size_and_history_boundaries(self):
        files = [{"added": 50, "deleted": 15}] * 11 + [{"added": 80, "deleted": 5}]
        items = [{"source_type": "code"}] * 4
        prior = {"last_review_commit": "a" * 40, "prior_items": items}
        for history in (None, prior):
            self.assertEqual(evidence.reviewer(files, history)[0], evidence.SOL)
            for large in (files + [{"added": 0, "deleted": 0}], files[:-1] + [{"added": 81, "deleted": 5}],
                          [], [{"added": None, "deleted": None}]):
                self.assertEqual(evidence.reviewer(large, history)[0], evidence.ASTRA)
        for problem in ({"last_review_commit": ""}, {"items_dropped": 1}, {"thread_error": "unavailable"},
                        {"prior_items": items + items[:1]}, {"prior_items": [{"source_type": "legacy"}]}):
            self.assertEqual(evidence.reviewer(files, {**prior, **problem})[0], evidence.ASTRA)

    def test_references_are_bounded_to_the_pinned_repository(self):
        body = "See #12, #12, other/project#45, https://github.com/o/r/issues/23 and https://github.com/o/x/issues/42"
        with patch.dict(os.environ, PR_REVIEW_GH_HOST="github.com"), patch.object(
            subprocess, "run", side_effect=[subprocess.CompletedProcess([], 0, stdout="issue title"),
                                            subprocess.TimeoutExpired("gh", 10)]
        ) as run:
            result = evidence.linked_issues("o/r", body)
        self.assertEqual([call.args[0][2] for call in run.call_args_list], ["repos/o/r/issues/12", "repos/o/r/issues/23"])
        self.assertIn("issue title", result)
        self.assertIn("unavailable", result)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tree = Path(temp.name)
        self.git("init", "-q")
        (self.tree / "README.md").write_text("Repository purpose\n")
        (self.tree / "module.py").write_text("old\n")
        self.base = self.commit()
        (self.tree / "early.txt").write_text("prior implementation\n" * 900)
        self.previous = self.commit()
        (self.tree / "module.py").write_text("corrected\n")
        self.head = self.commit()
        (self.tree / "module.py").write_text("not committed\n")
        self.data = {"worktree": str(self.tree), "base": self.base, "head": self.head,
                     "body": "Proposal", "repository": "o/r"}

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.tree), *args], text=True).strip()

    def commit(self):
        self.git("add", "README.md", "module.py", *(["early.txt"] if (self.tree / "early.txt").exists() else []))
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
                 "commit", "-qm", "change")
        return self.git("rev-parse", "HEAD")

    def test_same_head_uses_full_size_for_concept_but_only_new_changes_for_followup(self):
        with patch.object(evidence, "linked_issues", return_value="linked problem"):
            concept = evidence.prepare(self.data)
        self.assertEqual(concept["model"], evidence.ASTRA)
        for text in ("Proposal", "linked problem", "Repository purpose", "early.txt"):
            self.assertIn(text, concept["packet"])
        prior = {"last_review_commit": self.previous,
                 "prior_items": [{"source_type": "code", "path": "module.py", "line": 1}]}
        follow = evidence.prepare({**self.data, "prior": prior})
        self.assertEqual(follow["model"], evidence.SOL)
        self.assertIn("1: corrected", follow["packet"])
        self.assertIn("+corrected", follow["packet"])
        self.assertNotIn("not committed", follow["packet"])
        self.assertNotIn("early.txt", follow["packet"])

    def test_lost_commit_keeps_review_and_requests_direct_inspection(self):
        data = {**self.data, "prior": {"last_review_commit": "d" * 40, "prior_items": []}}
        output = subprocess.check_output([sys.executable, evidence.__file__], input=json.dumps(data), text=True)
        result = json.loads(output)
        self.assertEqual(result["model"], evidence.ASTRA)
        self.assertIn("Inspect the full PR", result["packet"])

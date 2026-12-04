import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pr_kind.py"
SPEC = importlib.util.spec_from_file_location("pr_kind", SCRIPT)
pr_kind = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pr_kind)


def decision(kind="docs_only", p_kind=0.97, p_facing=0.02, ok=True, **extra):
    return {
        "ok": ok, "model": "dm",
        "kind": {"kind": "choice", "value": kind, "probabilities": {kind: p_kind, "other": 0.0}},
        "user_facing": {"kind": "boolean", "probability": p_facing},
        **extra,
    }


class VerdictTests(unittest.TestCase):
    def test_confident_mechanical_change_skips_with_note(self):
        for kind in pr_kind.SKIPPABLE:
            with self.subTest(kind=kind):
                verdict = pr_kind.verdict_from(decision(kind, 0.93, 0.04), "m")
                self.assertTrue(verdict["skip"])
                self.assertEqual(verdict["note"], f"Concept review skipped: {kind} (decision model, 93%; user-facing 4%).")

    def test_thresholds_are_inclusive(self):
        self.assertTrue(pr_kind.verdict_from(decision(p_kind=0.85, p_facing=0.15), "m")["skip"])
        self.assertFalse(pr_kind.verdict_from(decision(p_kind=0.849, p_facing=0.0), "m")["skip"])
        self.assertFalse(pr_kind.verdict_from(decision(p_kind=1.0, p_facing=0.151), "m")["skip"])

    def test_anything_else_keeps_the_concept_review(self):
        cases = {
            "feature": decision("feature", 0.99, 0.0),
            "bug fix": decision("bug_fix", 0.99, 0.0),
            "other": decision("other", 0.99, 0.0),
            "user facing docs": decision("docs_only", 0.99, 0.6),
            "failed": decision(ok=False, error_kind="notEnabled"),
            "refused": {"ok": False, "error_kind": "refused", "kind": {"kind": "refused"}},
            "missing": None,
            "no user_facing answer": {**decision(), "user_facing": None},
            "garbage probability": decision(p_kind="high"),
            "out of range": decision(p_facing=-0.5),
            "probabilities not a map": {**decision(), "kind": {"value": "docs_only", "probabilities": [0.9]}},
        }
        for name, answer in cases.items():
            with self.subTest(name):
                verdict = pr_kind.verdict_from(answer, "m")
                self.assertFalse(verdict["skip"])
                self.assertEqual(verdict["note"], "")
                self.assertTrue(verdict["reason"])

    def test_cli_reads_the_decision_from_stdin(self):
        payload = json.dumps({"decision": decision(), "model": "m"})
        out = subprocess.run([sys.executable, str(SCRIPT), "verdict"], input=payload,
                             capture_output=True, text=True, check=True).stdout
        self.assertTrue(json.loads(out)["skip"])
        out = subprocess.run([sys.executable, str(SCRIPT), "verdict"], input="not json",
                             capture_output=True, text=True, check=True).stdout
        self.assertFalse(json.loads(out)["skip"])


class FactsTests(unittest.TestCase):
    def test_excerpt_omits_lock_files_and_caps_each_file(self):
        lines = (
            ["diff --git a/uv.lock b/uv.lock\n", "+lock\n" * 1]
            + ["diff --git a/big.py b/big.py\n"] + ["+x = 1\n"] * 2000
            + ["diff --git a/README.md b/README.md\n", "-recieve\n", "+receive\n"]
        )
        excerpt = pr_kind.excerpt_from(lines)
        self.assertIn("diff (lock file, contents omitted) a/uv.lock b/uv.lock", excerpt)
        self.assertNotIn("+lock", excerpt)
        self.assertIn("+receive", excerpt)
        self.assertLessEqual(len(excerpt), pr_kind.EXCERPT_CHARS + 200)

    def test_excerpt_stops_at_the_overall_cap(self):
        lines = []
        for i in range(50):
            lines += [f"diff --git a/f{i}.py b/f{i}.py\n"] + ["+y\n"] * 1000
        excerpt = pr_kind.excerpt_from(lines)
        self.assertTrue(excerpt.endswith("…[diff excerpt truncated]\n"))
        self.assertLessEqual(len(excerpt), pr_kind.EXCERPT_CHARS + 50)

    def test_facts_from_a_repository(self):
        with tempfile.TemporaryDirectory() as repo:
            git = lambda *args: subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True,
                                               text=True).stdout.strip()
            git("init", "-q")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "t")
            Path(repo, "old_name.py").write_text("".join(f"line {i}\n" for i in range(40)))
            Path(repo, "README.md").write_text("recieve\n")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("mv", "old_name.py", "new_name.py")
            Path(repo, "README.md").write_text("receive\n")
            Path(repo, "logo.bin").write_bytes(b"\0\1\2")
            git("add", ".")
            git("commit", "-qm", "head")
            head = git("rev-parse", "HEAD")
            result = pr_kind.facts([repo, base, head], json.dumps({"title": "Fix typo", "body": "x" * 5000}))
        self.assertTrue(result["ok"], result["error"])
        context = result["context"]
        self.assertEqual(context["title"], "Fix typo")
        self.assertTrue(context["description"].endswith("…[truncated]"))
        self.assertLess(len(context["description"]), 3100)
        files = {f["path"]: f for f in context["files"]}
        self.assertEqual(files["new_name.py"]["renamed_from"], "old_name.py")
        self.assertEqual((files["README.md"]["added"], files["README.md"]["deleted"]), (1, 1))
        self.assertIsNone(files["logo.bin"]["added"])
        self.assertEqual((context["lines_added"], context["lines_deleted"]), (1, 1))
        self.assertIn("+receive", context["diff_excerpt"])
        self.assertLess(len(json.dumps(context)), 256 * 1024)

    def test_file_list_is_capped(self):
        from unittest.mock import patch

        many = [{"path": f"f{i}.py", "added": 1, "deleted": 0} for i in range(pr_kind.MAX_FILES + 7)]
        with patch.object(pr_kind, "numstat", return_value=many), patch.object(pr_kind, "diff_excerpt", return_value=""):
            context = pr_kind.facts(["repo", "a", "b"], "{}")["context"]
        self.assertEqual(len(context["files"]), pr_kind.MAX_FILES)
        self.assertEqual(context["files_not_listed"], 7)
        self.assertEqual(context["files_changed"], pr_kind.MAX_FILES + 7)

    def test_unreadable_change_fails_soft(self):
        result = pr_kind.facts(["/nonexistent", "a", "b"], "{}")
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"])


if __name__ == "__main__":
    unittest.main()

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from leak_check import check  # noqa: E402
from redact import Redactor, find_leaks  # noqa: E402

ALLOWED = ["microsoft/conductor", "jrob5756/conductor-workflows"]
ENGINE = "/opt/tools/lib/site-packages/conductor"


class RedactorTests(unittest.TestCase):
    def setUp(self):
        self.redactor = Redactor(
            {"/Users/alice": "<HOME>", "alice": "<USER>", "alice-mbp": "<HOST>", "jrob5756": "<GH_USER>"},
            allowed_repos=ALLOWED, engine_dir=ENGINE, public_dirs=["workflows/ship"],
        )

    def test_personal_and_local_values_become_placeholders(self):
        text = self.redactor.text(
            "alice on alice-mbp ran /Users/alice/src/acme/app.py for bob@acme.io with "
            "ghp_abcdefghijklmnopqrstuvwxyz0123 against https://github.com/acme/secret/pull/7 "
            "and acme/secret#7 from 10.1.2.3 at commit 60fd4efaaf8e061e (#12)"
        )
        for raw in ("alice", "/Users", "bob@acme.io", "ghp_", "acme/secret", "10.1.2.3", "60fd4efa", "#12"):
            self.assertNotIn(raw, text)
        for placeholder in ("<USER>", "<HOST>", "<PATH>", "<EMAIL>", "<SECRET>", "<URL>", "<REPO>#<N>", "<IP>", "<HEX>"):
            self.assertIn(placeholder, text)
        self.assertIn("bob@acme.io", self.redactor.removed)

    def test_public_engine_and_workflow_paths_and_allowed_repos_survive(self):
        text = self.redactor.text(
            f"{ENGINE}/engine/workflow.py and /Users/alice/.conductor/cache/registries/x/abc/workflows/ship/workflow.yaml "
            "see https://github.com/microsoft/conductor/issues/5 and jrob5756/conductor-workflows#3"
        )
        self.assertIn("conductor/engine/workflow.py", text)
        self.assertIn("workflows/ship/workflow.yaml", text)
        self.assertIn("https://github.com/microsoft/conductor/issues/5", text)
        self.assertIn("jrob5756/conductor-workflows#3", text)
        self.assertNotIn("alice", text)
        lookalike = self.redactor.text("microsoft/conductor-internal#2 https://github.com/microsoft/conductor-internal")
        self.assertNotIn("conductor-internal", lookalike)

    def test_leaks_are_reported_by_kind_and_allowed_repos_are_not_leaks(self):
        removed = {"alice": "local username", "acme/secret": "private repository reference"}
        leaks = find_leaks("Ran as alice from /Users/bob/x; mail a@b.io; see acme/secret#4", removed,
                           allowed_repos=ALLOWED)
        self.assertEqual(leaks, ["email address", "home or temporary directory path", "local username",
                                 "private repository reference"])
        self.assertEqual(find_leaks("Filed in jrob5756/conductor-workflows by the monitor.",
                                    {"jrob5756": "GitHub login"}, allowed_repos=ALLOWED), [])


class LeakCheckDecisionTests(unittest.TestCase):
    BODY = "A sufficiently long body describing the generic problem and how to reproduce it."

    def decide(self, **draft):
        return check({"title": "Engine drops events", "body": self.BODY, **draft}, {}, public=True,
                     engine_repo=ALLOWED[0], workflows_repo=ALLOWED[1])

    def test_verdict_picks_the_repository(self):
        self.assertEqual(self.decide(verdict="engine")["target_repo"], "microsoft/conductor")
        self.assertEqual(self.decide(verdict="workflow")["target_repo"], "jrob5756/conductor-workflows")

    def test_private_workflow_bugs_and_foreign_duplicates_are_refused(self):
        private = check({"verdict": "workflow", "title": "t", "body": self.BODY}, {}, public=False,
                        engine_repo=ALLOWED[0], workflows_repo=ALLOWED[1])
        self.assertIn("a bug in a private workflow is not filed publicly", private["problems"])
        foreign = self.decide(verdict="engine", duplicate_of="https://github.com/acme/secret/issues/1")
        self.assertTrue(any("duplicate_of" in p for p in foreign["problems"]))
        same = self.decide(verdict="engine", duplicate_of="https://github.com/microsoft/conductor/issues/9")
        self.assertEqual((same["problems"], same["action"]), ([], "comment"))

    def test_an_engine_bug_the_supervisor_handed_over_is_filed_on_the_engine_unless_a_public_workflow_is_at_fault(self):
        from leak_check import handed_over_verdict

        for verdict in ("engine", "noise", "environment", ""):
            self.assertEqual(handed_over_verdict(verdict, public=True), "engine")
        self.assertEqual(handed_over_verdict("workflow", public=True), "workflow")
        self.assertEqual(handed_over_verdict("workflow", public=False), "engine")


class SemanticLeakCheckTests(unittest.TestCase):
    CHECK = {"case_id": "c1", "attempt": 1, "max_attempts": 3, "auto_file": True, "auto_skip": False}

    @staticmethod
    def answer(probability, kind="none", ok=True):
        return {"ok": ok, "private": {"kind": "boolean", "probability": probability},
                "kind": {"kind": "choice", "value": kind, "probabilities": {kind: 0.9}}}

    def test_a_likely_leak_goes_back_by_kind_and_a_clear_draft_keeps_its_route(self):
        from leak_check import semantic_review

        clear = semantic_review(self.answer(0.02, "person"), self.CHECK)
        self.assertEqual((clear["flagged"], clear["auto_file"], clear["kind"], clear["label"]),
                         (False, True, "", "clear (2%)"))
        flagged = semantic_review(self.answer(0.5, "customer"), self.CHECK)
        self.assertEqual((flagged["flagged"], flagged["retry"], flagged["auto_file"]), (True, True, False))
        self.assertIn("customer", flagged["kind_text"])
        self.assertIn("(50%)", flagged["label"])
        self.assertEqual(semantic_review(self.answer(0.9, "bogus"), self.CHECK)["kind_text"],
                         "something personal or private")

    def test_an_unavailable_model_never_blocks_a_draft_the_scan_passed(self):
        from leak_check import semantic_review

        for decision in ({"ok": False, "error_kind": "timeout"}, {}, {"ok": True}):
            result = semantic_review(decision, self.CHECK)
            self.assertEqual((result["available"], result["retry"], result["blocked"], result["auto_file"]),
                             (False, False, False, True))
        self.assertEqual(semantic_review({"ok": False, "error_kind": "noModel"}, self.CHECK)["label"],
                         "unavailable (noModel)")

    def test_flagged_drafts_count_toward_the_same_three_drafts(self):
        import leak_check
        from common import case_dir, empty_state, load_state, save_state

        def run(step, cfg):
            out = io.StringIO()
            with mock.patch.object(leak_check, "read_stdin_json", return_value=cfg), \
                    contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                step()
            return json.loads(out.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state = empty_state()
            state["signatures"]["fp"] = {"status": "analyzing"}
            save_state(state_path, state)
            folder = case_dir(state_path, "fp")
            folder.mkdir(parents=True)
            (folder / "case.json").write_text(json.dumps({"case_id": "c1", "public": True}))
            draft = {"verdict": "engine", "confidence": "high", "title": "Engine drops events",
                     "body": LeakCheckDecisionTests.BODY}
            cfg = {"state_file": str(state_path), "fingerprint": "fp", "engine_repo": ALLOWED[0],
                   "workflows_repo": ALLOWED[1], "decision_model": "dm", "draft": draft}
            verdicts = []
            for _ in range(3):
                passed = run(leak_check.main, cfg)
                self.assertTrue(passed["semantic"])
                verdicts.append(run(leak_check.semantic_main, {**cfg, "check": passed,
                                                               "decision": self.answer(0.9, "person")}))
            saved = load_state(state_path)["signatures"]["fp"]
            off = run(leak_check.main, {**cfg, "decision_model": ""})
        self.assertEqual([(v["attempt"], v["retry"], v["blocked"]) for v in verdicts],
                         [(1, True, False), (2, True, False), (3, False, True)])
        self.assertEqual(saved["status"], "blocked")
        self.assertIn("person", saved["reason"])
        self.assertFalse(off["semantic"], "an empty decision_model skips the check")


if __name__ == "__main__":
    unittest.main()

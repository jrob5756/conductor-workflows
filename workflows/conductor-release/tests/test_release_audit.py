import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release
import release_audit as audit


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name, "checkout")
        root.mkdir()
        self.root = root
        self.git("init", "-q", "-b", "main")
        (root / "changelog.d").mkdir()
        (root / "changelog.d/README.md").write_text("Contract\n")
        (root / "changelog.d/+bug.fixed.md").write_text("Old note\n")
        (root / "changelog.d/11.added.md").write_text("Keep me\n")
        (root / "pyproject.toml").write_text('[project]\nname = "conductor-cli"\nversion = "1.0.0"\n')
        (root / "uv.lock").write_text('[[package]]\nname = "conductor-cli"\nversion = "1.0.0"\n')
        self.git("add", "pyproject.toml", "uv.lock", "changelog.d")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "fix: bug (#12)")
        sha = self.git("rev-parse", "HEAD")
        self.wt = Path(tmp.name, "release")
        self.state = {"repo_root": str(root), "worktree_path": str(self.wt), "base_sha": sha,
                      "current_version": "1.0.0", "version": "1.0.1", "last_tag": "v1.0.0", "tag": "v1.0.1",
                      "branch": "chore/release-1.0.1", "fragments": ["+bug.fixed.md", "11.added.md"],
                      "commits": [{"sha": sha, "short": sha[:7], "pr": 12}]}
        self.pr = {"number": 12, "title": "Fix bug", "body": "Details", "mergeCommit": {"oid": sha}}
        release.prepare(self.state)
        self.proposal = {
            "entries": [{"commit": sha[:7], "category": "Fixed", "reason": "Fixed a bug",
                         "fragments": ["12.fixed.md", "12.changed.md"]}],
            "edits": [{"name": "12.fixed.md", "previous": "+bug.fixed.md", "text": "Corrected"},
                      {"name": "12.changed.md", "previous": "", "text": "New"}],
            "notes": ["Check compatibility"],
        }

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

    def apply(self, prepared):
        return audit.apply(self.state, False, prepared["evidence"], prepared["key"],
                           prepared["cached"] if prepared["cache_hit"] else self.proposal, prepared["cache_hit"])

    def test_retry_rebuilds_edits_in_a_clean_worktree_and_rechecks_prerequisites(self):
        with mock.patch.object(audit, "preflight") as check, mock.patch.object(audit, "gh_json", return_value=self.pr):
            first = audit.prepare(self.state, False)
            self.assertFalse(first["cache_hit"])
            summary = self.apply(first)
            release.prepare(self.state)
            retry = audit.prepare(self.state, False)
            self.assertTrue(retry["cache_hit"])
            self.assertEqual(check.call_count, 2)
            self.assertEqual(self.apply(retry), {**summary, "cache_hit": True})
            self.assertFalse((self.wt / "changelog.d/+bug.fixed.md").exists())
            self.assertEqual((self.wt / "changelog.d/11.added.md").read_text(), "Keep me\n")
            self.assertEqual((self.wt / "changelog.d/12.fixed.md").read_text(), "Corrected\n")
            self.assertEqual((self.wt / "changelog.d/12.changed.md").read_text(), "New\n")
            release.prepare(self.state)
            self.assertFalse(audit.prepare(self.state, True)["cache_hit"])
            self.pr["body"] += " Updated"
            self.assertFalse(audit.prepare(self.state, False)["cache_hit"])
            check.side_effect = audit.ReleaseError("not ready")
            self.assertRaisesRegex(audit.ReleaseError, "not ready", audit.prepare, self.state, False)

    def test_changed_inputs_and_corrupt_or_unusable_proposals_miss(self):
        with mock.patch.object(audit, "gh_json", return_value=self.pr):
            packet = audit.evidence(self.state, audit.fragments(self.state))
        path = audit.cache_path(self.state, False)
        key = audit.cache_key(packet)
        audit.save_cache(path, key, self.proposal)
        for field, new in (("base_sha", "other"), ("previous_tag", "v0.9.0"), ("version", "1.0.2"),
                           ("fragments", {"11.added.md": "changed"})):
            self.assertIsNone(audit.read_cache(path, audit.cache_key({**packet, field: new}), packet))
        with mock.patch.object(audit, "HERE", self.wt / "scripts"):
            (self.wt / "workflow.yaml").write_text("other model or prompt")
            self.assertNotEqual(audit.cache_key(packet), key)
        record = json.loads(path.read_text())
        record["proposal"]["edits"][0]["text"] = "tampered"
        path.write_text(json.dumps(record))
        self.assertIsNone(audit.read_cache(path, key, packet))
        path.write_text("{")
        self.assertIsNone(audit.read_cache(path, key, packet))
        audit.save_cache(path, key, {**self.proposal, "entries": []})
        self.assertIsNone(audit.read_cache(path, key, packet))

    def test_incomplete_or_unsafe_audits_never_write_or_get_cached(self):
        with mock.patch.object(audit, "preflight"), mock.patch.object(audit, "gh_json", return_value=self.pr):
            prepared = audit.prepare(self.state, False)
        for name in ("../12.fixed.md", "README.md", "12.fixed.md", "888.added.md"):
            with self.subTest(name=name):
                self.proposal["edits"][1]["name"] = name
                self.assertRaises(audit.ReleaseError, self.apply, prepared)
                self.assertEqual(release.changed_paths(str(self.wt)), [])
                self.assertFalse(audit.cache_path(self.state, False).exists())
        self.proposal["entries"] = []
        self.assertRaises(audit.ReleaseError, self.apply, prepared)

    def test_preflight_checks_the_lock_and_preview_but_never_probes_a_push_in_preview_mode(self):
        remote = self.state["base_sha"] + "\trefs/heads/main"
        with mock.patch.object(audit, "must", return_value=remote) as run, \
                mock.patch.object(audit, "pin_identity") as pin:
            audit.preflight(self.state, True)
            pin.assert_not_called()
            commands = [call.args[0] for call in run.call_args_list]
            self.assertIn(["uv", "lock", "--check", "--offline"], commands)
            self.assertIn(["make", "changelog-draft", "VERSION=1.0.1"], commands)
            self.assertFalse(any("push" in cmd for cmd in commands))
            audit.preflight(self.state, False)
            pin.assert_called_once_with()
            [probe] = [call.args[0] for call in run.call_args_list if "push" in call.args[0]]
            self.assertIn("--dry-run", probe)
            self.assertIn("credential.helper=!gh auth git-credential", probe)
            run.return_value = remote + "\nother\trefs/tags/v1.0.1"
            self.assertRaisesRegex(audit.ReleaseError, "Remote", audit.preflight, self.state, True)

    def test_large_diffs_do_not_hide_a_second_files_fix(self):
        diff = "diff --git a/a b/a\n+" + "x" * 50000 + "\ndiff --git a/b b/b\n+second fix"
        excerpt, truncated = audit.diff_evidence(diff)
        self.assertTrue(truncated)
        self.assertIn("second fix", excerpt)
        self.assertLess(len(excerpt), len(diff))

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_conflicts  # noqa: E402

ARGS = ["o/r", "7", "feature/1-x", "/repo", "main"]


def check(view=None, files=(), error=None):
    read = patch.object(check_conflicts, "read_pr",
                        side_effect=RuntimeError(error) if error else None,
                        return_value=view or {"state": "OPEN", "mergeable": "MERGEABLE", "headRefOid": "a" * 40})
    local = patch.object(check_conflicts, "conflicting_files", return_value=None if files is None else list(files))
    summary = patch.object(check_conflicts, "conflict_summary",
                           side_effect=lambda _root, _base, _branch, found: f"files: {', '.join(found)}")
    with read, local, summary:
        return check_conflicts.main(ARGS)


class CheckConflictsTests(unittest.TestCase):
    def test_clean_branch(self):
        out = check()
        self.assertEqual((out["ok"], out["conflicting"], out["conflict_summary"]), (True, False, ""))

    def test_github_or_git_reporting_conflicts_is_enough(self):
        github = check(view={"state": "OPEN", "mergeable": "CONFLICTING"}, files=None)
        self.assertTrue(github["conflicting"])
        local = check(view={"state": "OPEN", "mergeable": "UNKNOWN"}, files=["src/a.py"])
        self.assertTrue(local["conflicting"])
        self.assertEqual(local["conflict_summary"], "files: src/a.py")

    def test_a_github_failure_falls_back_to_git_and_never_blocks_a_clean_branch(self):
        clean = check(error="TLS handshake timeout")
        self.assertEqual((clean["ok"], clean["conflicting"]), (False, False))
        self.assertIn("TLS", clean["error"])
        conflicting = check(error="TLS handshake timeout", files=["src/a.py"])
        self.assertEqual((conflicting["ok"], conflicting["conflicting"]), (True, True))

    def test_a_pr_that_is_no_longer_open_is_not_sent_to_the_resolver(self):
        out = check(view={"state": "MERGED", "mergeable": "UNKNOWN"}, files=["src/a.py"])
        self.assertFalse(out["conflicting"])
        self.assertIn("merged", out["error"])


if __name__ == "__main__":
    unittest.main()

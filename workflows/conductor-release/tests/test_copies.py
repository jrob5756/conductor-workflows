from pathlib import Path
import unittest

WORKFLOWS = Path(__file__).resolve().parents[2]
SCRIPTS = WORKFLOWS / "conductor-release" / "scripts"


class CopyTests(unittest.TestCase):
    """conductor-release judges its PR's CI exactly as ship and pr-review do.

    The modules are copied, not imported from a sibling workflow, because a
    registry fetch downloads only this workflow's directory. Re-copy after
    changing them:
      cp workflows/pr-review/scripts/{ci,github_auth,merge_readiness}.py workflows/conductor-release/scripts/pr_review/
      cp workflows/ship/scripts/wait_for_ci.py workflows/conductor-release/scripts/
    """

    def test_pr_review_copies_match(self):
        names = sorted(path.name for path in (SCRIPTS / "pr_review").glob("*.py"))
        self.assertEqual(names, ["ci.py", "github_auth.py", "merge_readiness.py"])
        for name in names:
            with self.subTest(name=name):
                self.assertEqual((SCRIPTS / "pr_review" / name).read_bytes(),
                                 (WORKFLOWS / "pr-review" / "scripts" / name).read_bytes())

    def test_wait_for_ci_matches_ship(self):
        self.assertEqual((SCRIPTS / "wait_for_ci.py").read_bytes(),
                         (WORKFLOWS / "ship" / "scripts" / "wait_for_ci.py").read_bytes())


if __name__ == "__main__":
    unittest.main()

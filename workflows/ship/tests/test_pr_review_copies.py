from pathlib import Path
import unittest

WORKFLOWS = Path(__file__).resolve().parents[2]
COPIES = WORKFLOWS / "ship" / "scripts" / "pr_review"
SOURCE = WORKFLOWS / "pr-review" / "scripts"


class PrReviewCopyTests(unittest.TestCase):
    """ship's CI wait must judge CI exactly as pr-review does.

    The modules are copied, not imported from ../pr-review, because a registry
    fetch downloads only the workflow's own directory. Re-copy after changing
    pr-review: cp workflows/pr-review/scripts/<name> workflows/ship/scripts/pr_review/
    """

    def test_copies_match_pr_review(self):
        names = sorted(path.name for path in COPIES.glob("*.py"))
        self.assertEqual(names, ["ci.py", "github_auth.py", "merge_readiness.py"])
        for name in names:
            with self.subTest(name=name):
                self.assertEqual((COPIES / name).read_bytes(), (SOURCE / name).read_bytes(),
                                 f"ship/scripts/pr_review/{name} differs from pr-review/scripts/{name}")


if __name__ == "__main__":
    unittest.main()

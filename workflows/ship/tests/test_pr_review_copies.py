from pathlib import Path
import unittest

WORKFLOWS = Path(__file__).resolve().parents[2]
SOURCE = WORKFLOWS / "ship" / "scripts" / "pr_review"


class PrReviewCopyTests(unittest.TestCase):
    def test_basic_review_pins_the_same_github_identity_as_ship(self):
        self.assertEqual((WORKFLOWS / "pr-review-basic" / "scripts" / "github_auth.py").read_bytes(),
                         (SOURCE / "github_auth.py").read_bytes())


if __name__ == "__main__":
    unittest.main()

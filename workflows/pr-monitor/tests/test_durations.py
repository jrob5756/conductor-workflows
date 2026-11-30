from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from durations import MAX_WAIT_SECONDS, format_duration, parse_duration_seconds


class DurationTests(unittest.TestCase):
    def test_parses_single_and_compound_units(self):
        self.assertEqual(parse_duration_seconds("30s"), 30)
        self.assertEqual(parse_duration_seconds("5m"), 300)
        self.assertEqual(parse_duration_seconds("1h"), 3600)
        self.assertEqual(parse_duration_seconds("1h30m"), 5400)
        self.assertEqual(parse_duration_seconds("0m", allow_zero=True), 0)
        self.assertEqual(parse_duration_seconds(120), 120)
        self.assertEqual(parse_duration_seconds("90"), 90)

    def test_rejects_invalid_zero_negative_and_over_cap(self):
        with self.assertRaises(ValueError):
            parse_duration_seconds("0m", allow_zero=False)
        with self.assertRaises(ValueError):
            parse_duration_seconds("-5m")
        with self.assertRaises(ValueError):
            parse_duration_seconds("25h", max_seconds=MAX_WAIT_SECONDS)
        with self.assertRaises(ValueError):
            parse_duration_seconds("5x")
        with self.assertRaises(ValueError):
            parse_duration_seconds(True)

    def test_format_duration(self):
        self.assertEqual(format_duration(45), "45s")
        self.assertEqual(format_duration(60), "1m")
        self.assertEqual(format_duration(3600), "1h")
        self.assertEqual(format_duration(4500), "1h 15m")


if __name__ == "__main__":
    unittest.main()

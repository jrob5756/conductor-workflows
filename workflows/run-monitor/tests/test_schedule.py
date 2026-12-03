import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from schedule import MAX_WAIT_SECONDS, parse_schedule  # noqa: E402


def local(*args) -> datetime:
    """An aware UTC datetime for a wall-clock time in the test zone."""
    return datetime(*args).astimezone().astimezone(timezone.utc)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def test_durations_keep_interval_behavior(self):
        s = parse_schedule("5m")
        self.assertFalse(s.is_cron)
        now = local(2026, 12, 3, 10, 0)
        self.assertEqual(s.wait(None, now, same_session=True), (0.0, True))
        self.assertEqual(s.wait(now - timedelta(minutes=2), now, same_session=False), (0.0, True))
        self.assertEqual(s.wait(now - timedelta(minutes=2), now, same_session=True), (180.0, True))
        self.assertEqual(s.quiet_limit(now), 600.0)

    def test_rejects_bad_input(self):
        for bad in ["", "0m", "25h", "* * * *", "60 * * * *", "* * * * 8", "*/0 * * * *",
                    "5-1 * * * *", "0 0 30 2 *", "x * * * *", True]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_schedule(bad)

    def test_working_hours_on_weekdays(self):
        s = parse_schedule("*/15 8-18 * * mon-fri")
        self.assertEqual(s.next_after(local(2026, 12, 3, 10, 7)), local(2026, 12, 3, 10, 15))
        self.assertEqual(s.next_after(local(2026, 12, 3, 10, 15)), local(2026, 12, 3, 10, 30))
        self.assertEqual(s.next_after(local(2026, 12, 3, 18, 45)), local(2026, 12, 4, 8, 0))
        # Friday evening skips the weekend.
        self.assertEqual(s.next_after(local(2026, 12, 4, 18, 45)), local(2026, 12, 7, 8, 0))

    def test_union_of_expressions(self):
        s = parse_schedule("*/10 8-18 * * 1-5; 0 7-22 * * *")
        self.assertEqual(s.next_after(local(2026, 12, 3, 9, 1)), local(2026, 12, 3, 9, 10))
        # Saturday: only the hourly expression applies.
        self.assertEqual(s.next_after(local(2026, 12, 5, 9, 1)), local(2026, 12, 5, 10, 0))
        self.assertEqual(s.next_after(local(2026, 12, 5, 22, 30)), local(2026, 12, 6, 7, 0))

    def test_day_of_month_or_day_of_week(self):
        s = parse_schedule("0 9 1 * 1")  # the 1st, or any Monday
        self.assertEqual(s.next_after(local(2026, 12, 2, 0, 0)), local(2026, 12, 7, 9, 0))
        self.assertEqual(s.next_after(local(2026, 12, 28, 10, 0)), local(2027, 1, 1, 9, 0))
        self.assertEqual(parse_schedule("@daily").next_after(local(2026, 12, 3, 10, 0)), local(2026, 12, 4, 0, 0))
        self.assertEqual(parse_schedule("0 9 * * 7").next_after(local(2026, 12, 3, 0, 0)), local(2026, 12, 6, 9, 0))

    def test_cron_wait_polls_missed_times_and_sleeps_until_the_next(self):
        s = parse_schedule("*/15 8-18 * * 1-5")
        now = local(2026, 12, 3, 10, 20)
        self.assertEqual(s.wait(None, now, same_session=False), (0.0, True))
        # A scheduled time (10:15) passed since the last poll, even across a restart.
        self.assertEqual(s.wait(local(2026, 12, 3, 10, 5), now, same_session=False), (0.0, True))
        self.assertEqual(s.wait(local(2026, 12, 3, 10, 15), now, same_session=True), (600.0, True))
        # Friday evening: Monday 08:00 is past the 24h cap, so wake without polling.
        friday = local(2026, 12, 4, 18, 50)
        self.assertEqual(s.wait(local(2026, 12, 4, 18, 45), friday, same_session=True),
                         (float(MAX_WAIT_SECONDS), False))
        sunday = local(2026, 12, 6, 20, 0)
        self.assertEqual(s.wait(local(2026, 12, 4, 18, 45), sunday, same_session=True), (12 * 3600.0, True))

    def test_quiet_limit_allows_one_missed_poll(self):
        s = parse_schedule("*/15 8-18 * * 1-5")
        self.assertEqual(s.quiet_limit(local(2026, 12, 3, 10, 15)), 1800.0)
        # Overnight: from 18:45 the second poll is 08:15 the next day.
        self.assertEqual(s.quiet_limit(local(2026, 12, 3, 18, 45)), (13 * 60 + 30) * 60.0)
        self.assertEqual(s.quiet_limit(local(2026, 12, 4, 18, 45)), float(MAX_WAIT_SECONDS))

    def test_daylight_saving_changes(self):
        s = parse_schedule("30 2 * * *")
        # 2026-03-08 02:30 does not exist in New York; the run still moves forward.
        after = local(2026, 3, 8, 1, 0)
        self.assertGreater(s.next_after(after), after)
        hourly = parse_schedule("0 * * * *")
        # 2026-11-01 01:00 happens twice; the repeated hour is not polled again.
        first = hourly.next_after(local(2026, 11, 1, 0, 30))
        self.assertEqual(hourly.next_after(first) - first, timedelta(hours=2))


if __name__ == "__main__":
    unittest.main()

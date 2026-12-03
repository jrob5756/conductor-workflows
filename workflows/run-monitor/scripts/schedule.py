#!/usr/bin/env python3
"""Poll schedules: a fixed interval ("5m") or cron expressions in local time.

A schedule is either a duration ("90s", "5m", "1h30m"; at most 24h), polled
that long after the previous poll, or one or more standard 5-field cron
expressions joined with ";" (minute hour day-of-month month day-of-week,
evaluated in the machine's local time zone). Several expressions poll whenever
any of them fires, so "*/10 8-18 * * 1-5; 0 * * * *" polls every 10 minutes
during weekday working hours and hourly otherwise.

Cron fields accept "*", numbers, ranges ("8-18"), steps ("*/15", "0-30/5"),
lists ("1,15") and month/day names ("jan", "mon-fri"). Day-of-week 0 and 7 are
both Sunday. As in cron, when day-of-month and day-of-week are both restricted,
a day matching either one fires. The macros @hourly, @daily, @midnight,
@weekly, @monthly, @yearly and @annually are accepted too.

This file is identical in every monitor that uses it; keep the copies in sync.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

MAX_WAIT_SECONDS = 86400

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION_RE = re.compile(r"^(?:\d+(?:\.\d+)?[smhd])+$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)([smhd])", re.IGNORECASE)
_MACROS = {
    "@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *",
}
_MONTHS = {name: i for i, name in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_DAYS = {name: i for i, name in enumerate(["sun", "mon", "tue", "wed", "thu", "fri", "sat"])}
# (name, low, high, names) per cron field.
_FIELDS = (("minute", 0, 59, {}), ("hour", 0, 23, {}), ("day-of-month", 1, 31, {}),
           ("month", 1, 12, _MONTHS), ("day-of-week", 0, 7, _DAYS))
# Every combination repeats within 28 years (the Gregorian weekday/leap cycle).
_SEARCH_LIMIT = timedelta(days=366 * 28)


def _parse_field(text: str, name: str, low: int, high: int, names: dict[str, int]) -> frozenset[int]:
    def number(token: str) -> int:
        value = names.get(token.lower()) if names else None
        if value is None:
            if not token.isdigit():
                raise ValueError(f"Invalid {name} value {token!r}.")
            value = int(token)
        if not low <= value <= high:
            raise ValueError(f"{name} value {value} is outside {low}-{high}.")
        return value

    values: set[int] = set()
    for part in text.split(","):
        base, _, step_text = part.partition("/")
        step = 1
        if step_text:
            if not step_text.isdigit() or int(step_text) == 0:
                raise ValueError(f"Invalid {name} step {step_text!r}.")
            step = int(step_text)
        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, _, last = base.partition("-")
            start, end = number(first), number(last)
            if start > end:
                raise ValueError(f"Invalid {name} range {base!r}.")
        else:
            start = number(base)
            end = high if step_text else start
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    any_day: bool  # day-of-month is "*"
    any_weekday: bool  # day-of-week is "*"

    @classmethod
    def parse(cls, text: str) -> "Cron":
        expr = _MACROS.get(text.strip().lower(), text)
        fields = expr.split()
        if len(fields) != 5:
            raise ValueError(f"Cron expression {text.strip()!r} needs 5 fields (minute hour day month weekday).")
        minutes, hours, days, months, weekdays = (
            _parse_field(field, *spec) for field, spec in zip(fields, _FIELDS))
        return cls(minutes, hours, days, months, frozenset(d % 7 for d in weekdays),
                   fields[2].startswith("*"), fields[4].startswith("*"))

    def matches_day(self, day: datetime) -> bool:
        if day.month not in self.months:
            return False
        dom = day.day in self.days
        dow = (day.weekday() + 1) % 7 in self.weekdays
        if self.any_day or self.any_weekday:
            return dom and dow
        return dom or dow

    def next_after(self, wall: datetime) -> datetime | None:
        """The first matching wall-clock minute strictly after ``wall`` (naive local time)."""
        t = wall.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = t + _SEARCH_LIMIT
        while t < limit:
            if not self.matches_day(t):
                t = (t + timedelta(days=1)).replace(hour=0, minute=0)
            elif t.hour not in self.hours:
                t = (t + timedelta(hours=1)).replace(minute=0)
            elif t.minute not in self.minutes:
                t += timedelta(minutes=1)
            else:
                return t
        return None


def _local_wall(moment: datetime) -> datetime:
    return moment.astimezone().replace(tzinfo=None)


def _from_wall(wall: datetime) -> datetime:
    return wall.astimezone().astimezone(timezone.utc)


def _duration_seconds(text: str) -> int:
    try:
        return int(round(float(text)))
    except ValueError:
        return int(round(sum(float(n) * _UNIT_SECONDS[u.lower()] for n, u in _TOKEN_RE.findall(text))))


@dataclass(frozen=True)
class Schedule:
    text: str
    interval: int = 0  # seconds; 0 for a cron schedule
    crons: tuple[Cron, ...] = ()

    @property
    def is_cron(self) -> bool:
        return bool(self.crons)

    def next_after(self, moment: datetime) -> datetime:
        """The next poll time strictly after ``moment`` (an aware datetime), in UTC."""
        if not self.is_cron:
            return moment.astimezone(timezone.utc) + timedelta(seconds=self.interval)
        wall = _local_wall(moment)
        times = [t for t in (cron.next_after(wall) for cron in self.crons) if t is not None]
        nxt = _from_wall(min(times))
        # A wall time skipped by a DST change can map to the past; step over it.
        return nxt if nxt > moment else self.next_after(moment + timedelta(minutes=1))

    def wait(self, last_poll: datetime | None, now: datetime, *, same_session: bool) -> tuple[float, bool]:
        """Seconds to sleep before the next poll, and whether to poll after sleeping.

        An interval waits out the rest of the interval since this session's
        previous poll; a new session polls at once. A cron schedule polls at once
        if a scheduled time passed since the last poll (one missed or due now),
        and otherwise sleeps until the next one. Sleeps never exceed 24 hours;
        when the next poll is further away, the caller wakes, skips the poll and
        waits again.
        """
        if not self.is_cron:
            if self.interval <= 0 or not same_session or last_poll is None:
                return 0.0, True
            elapsed = (now - last_poll).total_seconds()
            return max(0.0, min(float(self.interval), self.interval - elapsed)), True
        if last_poll is None:
            return 0.0, True
        due = self.next_after(last_poll)
        seconds = (due - now).total_seconds()
        if seconds <= 0:
            return 0.0, True
        if seconds > MAX_WAIT_SECONDS:
            return float(MAX_WAIT_SECONDS), False
        return seconds, True

    def quiet_limit(self, since: datetime) -> float:
        """Longest a run can log nothing after ``since`` without having missed two polls.

        The poll step sleeps until the next scheduled time (at most 24 hours),
        so a healthy run logs again by then; one more scheduled time is allowed
        as slack. For an interval this is twice the interval.
        """
        if not self.is_cron:
            return 2.0 * self.interval
        first = self.next_after(since)
        second = min(self.next_after(first), since + timedelta(seconds=MAX_WAIT_SECONDS))
        return max(0.0, (second - since).total_seconds())


def parse_schedule(value: object) -> Schedule:
    """Parse a duration ("5m", 300) or cron expressions ("*/10 8-18 * * 1-5; 0 * * * *")."""
    if isinstance(value, bool):
        raise ValueError(f"Schedule must be a duration or cron expression, not {value!r}.")
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Schedule cannot be empty.")
    text = value.strip()
    if _DURATION_RE.match(text) or re.fullmatch(r"\d+(?:\.\d+)?", text):
        seconds = _duration_seconds(text)
        if seconds <= 0:
            raise ValueError(f"Schedule interval must be greater than 0: {text!r}.")
        if seconds > MAX_WAIT_SECONDS:
            raise ValueError(f"Schedule interval {text!r} exceeds 24h; use a cron expression for longer gaps.")
        return Schedule(text, interval=seconds)
    crons = tuple(Cron.parse(part) for part in text.split(";") if part.strip())
    if not crons:
        raise ValueError("Schedule cannot be empty.")
    schedule = Schedule(text, crons=crons)
    if all(cron.next_after(datetime(2000, 1, 1)) is None for cron in crons):
        raise ValueError(f"Schedule {text!r} never fires.")
    return schedule

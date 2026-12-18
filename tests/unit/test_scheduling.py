"""Schedule triggers: time zones, daylight saving gaps and overlaps, weekly/monthly rules."""

from __future__ import annotations

import datetime as dt
import itertools

import pytest

from axiom_api.scheduling import Trigger, next_occurrence, occurrences

UTC = dt.UTC


def utc(*a: int) -> dt.datetime:
    return dt.datetime(*a, tzinfo=UTC)


def test_daily_in_london_follows_local_time_across_dst() -> None:
    t = Trigger(kind="daily", time="09:00")
    occ = occurrences(t, "Europe/London", utc(2026, 3, 27), utc(2026, 3, 31))
    # 09:00 GMT = 09:00Z before 29 March, 09:00 BST = 08:00Z after.
    assert [o.at for o in occ] == [
        utc(2026, 3, 27, 9),
        utc(2026, 3, 28, 9),
        utc(2026, 3, 29, 8),
        utc(2026, 3, 30, 8),
    ]
    assert [o.key for o in occ][:2] == ["2026-03-27T09:00", "2026-03-28T09:00"]


def test_nonexistent_local_time_is_shifted_forward_once() -> None:
    t = Trigger(kind="daily", time="01:30")  # 01:00–02:00 does not exist on 29 March 2026 in London
    occ = occurrences(t, "Europe/London", utc(2026, 3, 28, 12), utc(2026, 3, 30, 12))
    assert len(occ) == 2
    gap = occ[0]
    assert gap.key == "2026-03-29T01:30" and gap.at == utc(2026, 3, 29, 1, 30)  # = 02:30 BST
    assert "does not exist" in gap.note and "02:30" in gap.note


def test_repeated_local_time_runs_once_at_first() -> None:
    t = Trigger(kind="daily", time="01:30")  # 01:00–02:00 occurs twice on 25 October 2026
    occ = occurrences(t, "Europe/London", utc(2026, 10, 24, 12), utc(2026, 10, 26, 12))
    first = next(o for o in occ if o.key == "2026-10-25T01:30")
    assert first.at == utc(2026, 10, 25, 0, 30)  # BST, the earlier of the two instants
    assert sum(o.key == "2026-10-25T01:30" for o in occ) == 1 and "twice" in first.note


def test_hourly_counts_and_keys_are_unique_through_dst() -> None:
    t = Trigger(kind="hourly", minute=15)
    spring = occurrences(t, "America/New_York", utc(2026, 3, 8, 4, 30), utc(2026, 3, 9, 4, 30))
    fall = occurrences(t, "America/New_York", utc(2026, 11, 1, 3, 30), utc(2026, 11, 2, 4, 30))
    for occ in (spring, fall):
        assert len({o.key for o in occ}) == len(occ)
        assert all(a.at < b.at for a, b in itertools.pairwise(occ))
    assert len(spring) == 24  # one run per elapsed hour; 02:15 (gap) merges into 03:15
    assert len(fall) == 24  # 01:15 runs once, not twice


def test_weekly_and_monthly_rules() -> None:
    weekly = Trigger(kind="weekly", time="18:00", weekdays=[4, 0, 0])
    assert weekly.weekdays == [0, 4]
    occ = occurrences(weekly, "UTC", utc(2026, 12, 1), utc(2026, 12, 15))
    assert [o.at.weekday() for o in occ] == [4, 0, 4, 0]  # 1 Dec 2026 is a Tuesday
    monthly = Trigger(kind="monthly", time="06:00", day_of_month=28)
    occ = occurrences(monthly, "Asia/Tokyo", utc(2026, 1, 1), utc(2026, 4, 1))
    assert [o.key for o in occ] == ["2026-01-28T06:00", "2026-02-28T06:00", "2026-03-28T06:00"]
    assert occ[0].at == utc(2026, 1, 27, 21)
    assert next_occurrence(monthly, "Asia/Tokyo", utc(2026, 3, 28)).key == "2026-04-28T06:00"


def test_invalid_triggers_and_zones() -> None:
    with pytest.raises(ValueError):
        Trigger(kind="weekly", time="09:00")
    with pytest.raises(ValueError):
        Trigger(kind="daily", time="24:00")
    with pytest.raises(ValueError):
        occurrences(Trigger(kind="daily"), "Mars/Olympus", utc(2026, 1, 1), utc(2026, 1, 2))

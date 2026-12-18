"""Schedule triggers in a named time zone (P7.2). Pure functions; no I/O.

Occurrences are defined on the local wall clock of the schedule's IANA time zone:

* hourly  – every hour at minute M;
* daily   – every day at HH:MM;
* weekly  – at HH:MM on the given weekdays (0 = Monday);
* monthly – at HH:MM on day D (1–28, so every month has it).

Daylight-saving rules (documented and tested):
* a wall time that does not exist (clocks jump forward) runs at the same instant the
  pre-transition offset gives, i.e. shifted forward by the gap (02:30 → 03:30);
* a wall time that occurs twice (clocks fall back) runs once, at its first occurrence;
* if a shifted time lands on the same instant as a real wall time (hourly), it runs once.

Each occurrence has a stable key ``<local wall time ISO>`` used for idempotency.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator

UTC = dt.UTC
MAX_OCCURRENCES = 5_000


class Trigger(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["hourly", "daily", "weekly", "monthly"]
    time: str = Field(
        "09:00",
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description="Local HH:MM (daily/weekly/monthly)",
    )
    minute: int = Field(0, ge=0, le=59, description="Minute past each hour (hourly)")
    weekdays: list[int] = Field(
        default_factory=list, description="0 = Monday … 6 = Sunday (weekly)"
    )
    day_of_month: int = Field(1, ge=1, le=28, description="Day of month (monthly)")

    @model_validator(mode="after")
    def _check(self) -> Trigger:
        if self.kind == "weekly":
            if not self.weekdays or any(d < 0 or d > 6 for d in self.weekdays):
                raise ValueError("weekly triggers need weekdays between 0 (Monday) and 6 (Sunday)")
            self.weekdays = sorted(set(self.weekdays))
        return self


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown time zone {name!r}") from exc


@dataclass(frozen=True)
class Occurrence:
    key: str  # local wall time, ISO (idempotency key)
    at: dt.datetime  # UTC instant it runs
    note: str = ""


def _resolve(wall: dt.datetime, tz: ZoneInfo) -> tuple[dt.datetime, str]:
    """Wall time → UTC instant under the documented DST rules."""
    first = wall.replace(tzinfo=tz, fold=0)
    utc = first.astimezone(UTC)
    back = utc.astimezone(tz).replace(tzinfo=None)
    if back != wall:  # nonexistent: the pre-transition offset shifts it forward by the gap
        return utc, f"local {wall:%H:%M} does not exist (DST gap); ran at {back:%H:%M}"
    second = wall.replace(tzinfo=tz, fold=1).astimezone(UTC)
    if second != utc:
        return utc, f"local {wall:%H:%M} occurs twice (DST overlap); ran once, at the first"
    return utc, ""


def _walls(trigger: Trigger, day: dt.date) -> list[dt.datetime]:
    if trigger.kind == "hourly":
        return [dt.datetime(day.year, day.month, day.day, h, trigger.minute) for h in range(24)]
    hh, mm = (int(x) for x in trigger.time.split(":"))
    if trigger.kind == "weekly" and day.weekday() not in trigger.weekdays:
        return []
    if trigger.kind == "monthly" and day.day != trigger.day_of_month:
        return []
    return [dt.datetime(day.year, day.month, day.day, hh, mm)]


def occurrences(
    trigger: Trigger, tz_name: str, after: dt.datetime, until: dt.datetime
) -> list[Occurrence]:
    """Occurrences with ``after < at <= until`` (both UTC-aware), in time order."""
    tz = zone(tz_name)
    day = after.astimezone(tz).date() - dt.timedelta(days=1)
    last = until.astimezone(tz).date() + dt.timedelta(days=1)
    out: list[Occurrence] = []
    while day <= last:
        for wall in _walls(trigger, day):
            at, note = _resolve(wall, tz)
            if after < at <= until:
                out.append(Occurrence(wall.isoformat(timespec="minutes"), at, note))
                if len(out) >= MAX_OCCURRENCES:
                    return out
        day += dt.timedelta(days=1)
    # A shifted gap time can land on the same instant as a real wall time (hourly triggers):
    # run that instant once, under the real wall time's key.
    by_instant: dict[dt.datetime, Occurrence] = {}
    for o in sorted(out, key=lambda o: (o.at, "does not exist" in o.note)):
        by_instant.setdefault(o.at, o)
    return list(by_instant.values())


def next_occurrence(trigger: Trigger, tz_name: str, after: dt.datetime) -> Occurrence:
    """The first occurrence strictly after ``after`` (searches up to ~13 months)."""
    for span in (2, 40, 400):
        found = occurrences(trigger, tz_name, after, after + dt.timedelta(days=span))
        if found:
            return found[0]
    raise ValueError("the trigger never fires")  # pragma: no cover - validated triggers always fire

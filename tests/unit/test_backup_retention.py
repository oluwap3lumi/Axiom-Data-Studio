"""ADR-028: grandfather-father-son retention of local backup archives."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from axiom_api.backup import archive_name
from axiom_api.backup_retention import Policy, plan, prune
from axiom_engine.errors import EngineError

START = dt.datetime(2026, 1, 1, 2, 15, tzinfo=dt.UTC)


def _nightly(days: int) -> list[str]:
    return [archive_name(START + dt.timedelta(days=d), encrypted=True) for d in range(days)]


def test_daily_weekly_monthly_selection() -> None:
    names = _nightly(400)  # 2026-01-01 .. 2027-02-04
    keep, delete = plan(names, Policy(keep_last=2, keep_daily=7, keep_weekly=5, keep_monthly=12))
    kept = sorted(keep)
    newest = names[-1]
    assert newest in keep and "last" in keep[newest]
    daily = [n for n, r in keep.items() if "daily" in r]
    assert len(daily) == 7 and set(names[-7:]) == set(daily)
    assert len([n for n, r in keep.items() if "weekly" in r]) == 5
    monthly = sorted(n for n, r in keep.items() if "monthly" in r)
    assert len(monthly) == 12
    assert monthly[0].startswith("axiom-backup-20260331")  # newest of March 2026
    assert len(kept) + len(delete) == len(names)
    assert not set(kept) & set(delete)


def test_other_files_and_bad_policies(tmp_path: Path) -> None:
    for name in [*_nightly(10), "notes.txt", "axiom-backup-garbage.zip"]:
        (tmp_path / name).write_bytes(b"x")
        if name.startswith("axiom-backup-2026"):
            (tmp_path / (name + ".sig.json")).write_bytes(b"{}")
    dry = prune(
        tmp_path, Policy(keep_last=1, keep_daily=3, keep_weekly=0, keep_monthly=0), confirm=False
    )
    assert len(dry["delete"]) == 7 and dry["deleted"] == []
    assert len(list(tmp_path.iterdir())) == 22
    done = prune(
        tmp_path, Policy(keep_last=1, keep_daily=3, keep_weekly=0, keep_monthly=0), confirm=True
    )
    assert len(done["deleted"]) == 7
    left = sorted(p.name for p in tmp_path.iterdir())
    assert "notes.txt" in left and "axiom-backup-garbage.zip" in left
    assert len(left) == 2 + 3 * 2  # three archives with their signatures
    with pytest.raises(EngineError):
        prune(tmp_path, Policy(keep_last=0), confirm=True)

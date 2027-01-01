"""ADR-028: retention of local backup archives (``axiom-admin backup-prune``).

Grandfather-father-son: keep the newest ``keep_last`` archives, plus the newest archive of
each of the last ``keep_daily`` days, ``keep_weekly`` ISO weeks and ``keep_monthly`` months
that have one. Everything else is deleted, with its ``.sig.json``.

Only files named ``axiom-backup-<UTC>.zip[.enc]`` (as ``axiom-admin backup DIR`` writes them)
are considered; anything else in the directory is left alone. Without ``confirm`` nothing is
deleted and the plan is returned. Off-site copies are retained by the bucket (S3 Object Lock
and lifecycle rules), not by this command.
"""

from __future__ import annotations

import datetime as dt
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from axiom_api.backup import ARCHIVE_NAME_RE, signature_path
from axiom_engine.errors import EngineError


@dataclass(frozen=True)
class Policy:
    keep_last: int = 3
    keep_daily: int = 7
    keep_weekly: int = 5
    keep_monthly: int = 12

    def validated(self) -> Policy:
        if self.keep_last < 1:
            raise EngineError("invalid_option", "--keep-last must be at least 1.")
        for name, value in (
            ("--keep-daily", self.keep_daily),
            ("--keep-weekly", self.keep_weekly),
            ("--keep-monthly", self.keep_monthly),
        ):
            if not 0 <= value <= 10000:
                raise EngineError("invalid_option", f"{name} must be between 0 and 10000.")
        return self


def archive_time(name: str) -> dt.datetime | None:
    m = ARCHIVE_NAME_RE.match(name)
    if m is None:
        return None
    return dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.UTC)


def plan(names: list[str], policy: Policy) -> tuple[dict[str, list[str]], list[str]]:
    """(kept name -> reasons, names to delete), newest first."""
    dated = sorted(((t, n) for n in names if (t := archive_time(n)) is not None), reverse=True)
    keep: dict[str, list[str]] = {}
    for _, name in dated[: policy.keep_last]:
        keep.setdefault(name, []).append("last")
    buckets: tuple[tuple[str, int, Callable[[dt.datetime], object]], ...] = (
        ("daily", policy.keep_daily, lambda t: t.date()),
        ("weekly", policy.keep_weekly, lambda t: t.isocalendar()[:2]),
        ("monthly", policy.keep_monthly, lambda t: (t.year, t.month)),
    )
    for reason, limit, key in buckets:
        seen: set[object] = set()
        for when, name in dated:
            k = key(when)
            if k in seen:
                continue
            if len(seen) >= limit:
                break
            seen.add(k)
            keep.setdefault(name, []).append(reason)
    delete = [name for _, name in dated if name not in keep]
    return keep, delete


def _remove(path: Path) -> None:
    if not path.exists():
        return
    if os.name == "nt":
        path.chmod(stat.S_IWRITE | stat.S_IREAD)  # archives are published read-only
    path.unlink()


def prune(directory: Path, policy: Policy, *, confirm: bool) -> dict[str, Any]:
    policy = policy.validated()
    if not directory.is_dir():
        raise EngineError("not_found", "The backup directory does not exist.")
    names = [p.name for p in directory.iterdir() if p.is_file() and not p.is_symlink()]
    keep, delete = plan(names, policy)
    deleted: list[str] = []
    if confirm:
        for name in delete:
            archive = directory / name
            _remove(archive)
            _remove(signature_path(archive))
            deleted.append(name)
    return {
        "directory": str(directory),
        "policy": policy.__dict__,
        "kept": [{"name": n, "reasons": r} for n, r in keep.items()],
        "delete": delete,
        "deleted": deleted,
        "confirmed": confirm,
    }

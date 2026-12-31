"""``axiom-admin`` object-storage commands (ADR-024).

uv run axiom-admin storage-check [--other-bucket NAME]   # bucket exposure, encryption, versioning
uv run axiom-admin storage-orphans                        # unreferenced objects (report only)
uv run axiom-admin storage-delete-orphans [--older-than-days N] [--confirm]   # dry run without
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from typing import Any

from axiom_api.settings import Settings
from axiom_engine.errors import EngineError

COMMANDS = ("storage-check", "storage-orphans", "storage-delete-orphans")


def add_parsers(sub: Any) -> None:
    c = sub.add_parser(
        "storage-check",
        help="object storage: report public exposure, encryption and versioning (ADR-024)",
    )
    c.add_argument(
        "--other-bucket",
        action="append",
        default=[],
        help="also confirm these credentials are refused by this bucket (repeatable)",
    )
    o = sub.add_parser("storage-orphans", help="count objects no artifact references")
    d = sub.add_parser(
        "storage-delete-orphans",
        help="delete unreferenced objects older than the grace period (dry run without --confirm)",
    )
    d.add_argument("--older-than-days", type=int, help="default: AXIOM_S3_ORPHAN_GRACE_DAYS")
    d.add_argument("--confirm", action="store_true", help="really delete (audited)")
    for cmd in (c, o, d):
        cmd.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")


def run(settings: Settings, cmd: str, args: argparse.Namespace) -> int:
    from axiom_api.objectstore import S3BlobRemote  # noqa: PLC0415

    if not settings.object_store:
        print("error: no_object_store: AXIOM_S3_BUCKET is not set", file=sys.stderr)
        return 2
    remote = S3BlobRemote(settings)
    try:
        if cmd == "storage-check":
            return _check(remote, args.other_bucket)
        return _orphans(settings, remote, cmd, args)
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 2


def _check(remote: Any, other_buckets: list[str]) -> int:
    remote.check()
    checks = remote.inspect_bucket()
    strict = remote.settings.s3_checks == "strict"
    problems = [
        f"{c.name}: {c.detail}"
        for c in checks
        if c.status == "unsafe" or (strict and c.status == "unverified")
    ]
    others = {}
    for bucket in other_buckets:
        others[bucket] = remote.can_reach(bucket)
        if others[bucket] != "denied":
            problems.append(f"other bucket {bucket}: {others[bucket]}, expected denied")
    out = {
        "bucket": remote.bucket,
        "prefix": remote.prefix,
        "sse": remote.sse or "none",
        "checks_mode": remote.settings.s3_checks,
        "versioning_required": remote.settings.s3_versioning == "required",
        "checks": [asdict(c) for c in checks],
        "other_buckets": others,
        "problems": problems,
    }
    print(json.dumps(out, indent=2))
    return 1 if problems else 0


def _orphans(settings: Settings, remote: Any, cmd: str, args: argparse.Namespace) -> int:
    from axiom_api.auth.audit import Event, record  # noqa: PLC0415
    from axiom_api.persistence.db import engine_for, make_session_factory  # noqa: PLC0415
    from axiom_api.services.storage_gc import delete_orphans  # noqa: PLC0415

    if not settings.database_url and not settings.database_path.is_file():
        print(f"error: no_workspace: no metadata database in {settings.home}", file=sys.stderr)
        return 2
    days = getattr(args, "older_than_days", None) or settings.s3_orphan_grace_days
    confirm = cmd == "storage-delete-orphans" and args.confirm
    engine = engine_for(settings, "admin")
    factory = make_session_factory(engine)
    try:
        report = delete_orphans(factory, remote, older_than_days=days, confirm=confirm)
        if confirm:
            record(
                factory,
                Event(
                    action="admin storage-delete-orphans",
                    outcome="ok" if not report.failed and not report.lost else "partial",
                    status=200,
                    target={
                        "older_than_days": days,
                        "deleted": report.deleted,
                        "bytes": report.deleted_bytes,
                        "restored": report.restored,
                        "failed": report.failed,
                        "lost": len(report.lost),
                    },
                ),
            )
    finally:
        engine.dispose()
    print(json.dumps(asdict(report), indent=2))
    if cmd == "storage-delete-orphans" and not confirm:
        print("dry run: nothing deleted; add --confirm to delete", file=sys.stderr)
    return 1 if report.failed or report.lost else 0

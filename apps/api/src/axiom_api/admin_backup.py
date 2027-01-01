"""ADR-028 ``axiom-admin`` commands: retention, off-site copies and recovery checks.

uv run axiom-admin backup-prune /var/backups/axiom [--keep-daily 7 ...] [--confirm]
uv run axiom-admin backup-push /var/backups/axiom/axiom-backup-20270101T021500Z.zip.enc
uv run axiom-admin backup-list
uv run axiom-admin backup-pull axiom-backup-20270101T021500Z.zip.enc /srv/restore-test
uv run axiom-admin backup-offsite-check
uv run axiom-admin recovery-check [--objects full|head|none]

Each prints JSON. Exit 0: done; 1: a check failed (damage, missing objects, unsafe bucket);
2: unusable input or configuration.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import signal
import sys
from pathlib import Path
from typing import Any

from axiom_api.settings import Settings
from axiom_engine.errors import EngineError

COMMANDS = (
    "backup-prune",
    "backup-push",
    "backup-pull",
    "backup-list",
    "backup-offsite-check",
    "recovery-check",
)
_FAILED_CHECK = frozenset(
    {"offsite_corrupt", "offsite_unlocked", "offsite_unencrypted", "offsite_unsafe"}
)
HOME_HELP = "workspace (default: AXIOM_HOME or ./.axiom)"


def add_parsers(sub: Any) -> None:
    home = {"help": HOME_HELP}
    pr = sub.add_parser(
        "backup-prune", help="delete old local archives by a retention policy (dry run by default)"
    )
    pr.add_argument("directory")
    pr.add_argument("--keep-last", type=int, default=3, help="newest archives kept (default 3)")
    pr.add_argument("--keep-daily", type=int, default=7, help="days with one kept (default 7)")
    pr.add_argument("--keep-weekly", type=int, default=5, help="weeks with one kept (default 5)")
    pr.add_argument(
        "--keep-monthly", type=int, default=12, help="months with one kept (default 12)"
    )
    pr.add_argument("--confirm", action="store_true", help="really delete (audited)")
    pr.add_argument("--home", **home)
    pu = sub.add_parser("backup-push", help="copy an encrypted archive to the off-site bucket")
    pu.add_argument("archive")
    pu.add_argument("--home", **home)
    ls = sub.add_parser("backup-list", help="list archives in the off-site bucket")
    ls.add_argument("--home", **home)
    pl = sub.add_parser(
        "backup-pull", help="download an off-site archive (and its signature), checksum-verified"
    )
    pl.add_argument("name")
    pl.add_argument("directory")
    pl.add_argument("--home", **home)
    oc = sub.add_parser(
        "backup-offsite-check", help="report the off-site bucket's versioning and Object Lock"
    )
    oc.add_argument("--home", **home)
    rc = sub.add_parser(
        "recovery-check",
        help="check schema, foreign keys, audit chain and every artifact object",
    )
    rc.add_argument("--objects", choices=("full", "head", "none"), default="full")
    rc.add_argument("--home", **home)


def cleanup_on_sigterm() -> None:
    """Turn SIGTERM (systemd stop, timeouts) into a normal exit, so ``finally`` blocks remove
    plaintext staging instead of leaving it behind."""
    if hasattr(signal, "SIGTERM"):
        with contextlib.suppress(ValueError):  # not the main thread (tests): nothing to do
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))


def push(settings: Settings, archive: Path) -> tuple[dict[str, Any], int]:
    """Copy off-site; recorded for monitoring (``backup_offsite``) and in the audit log."""
    from axiom_api.backup_offsite import Offsite  # noqa: PLC0415
    from axiom_api.fleet import record_ops_run  # noqa: PLC0415
    from axiom_api.persistence.db import utcnow  # noqa: PLC0415
    from axiom_api.recovery import audit  # noqa: PLC0415

    started = utcnow()
    try:
        result = Offsite(settings).push(archive)
    except EngineError as exc:
        record_ops_run(settings, "backup_offsite", "failed", started, {"error": exc.code})
        audit(settings, "admin backup-push", False, {"archive": archive.name, "error": exc.code})
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return {"ok": False, "error": exc.code}, 1 if exc.code in _FAILED_CHECK else 2
    record_ops_run(settings, "backup_offsite", "ok", started, {"bytes": result["bytes"]})
    audit(
        settings,
        "admin backup-push",
        True,
        {
            "archive": archive.name,
            "sha256": result["sha256"],
            "locked_until": result.get("locked_until"),
        },
    )
    return {"ok": True, **result}, 0


def run(settings: Settings, cmd: str, args: argparse.Namespace) -> int:
    try:
        return _run(settings, cmd, args)
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 1 if exc.code in _FAILED_CHECK else 2


def _run(settings: Settings, cmd: str, args: argparse.Namespace) -> int:
    from axiom_api.backup_offsite import Offsite  # noqa: PLC0415
    from axiom_api.backup_retention import Policy, prune  # noqa: PLC0415
    from axiom_api.recovery import audit, check_deployment  # noqa: PLC0415

    if cmd == "backup-push":
        result, code = push(settings, Path(args.archive))
        print(json.dumps(result, indent=2))
        return code
    if cmd == "backup-list":
        print(json.dumps(Offsite(settings).list(), indent=2))
        return 0
    if cmd == "backup-pull":
        from axiom_api.recovery import audit  # noqa: PLC0415

        pulled = Offsite(settings).pull(args.name, Path(args.directory))
        # Usually run on a recovery machine without a database: then nothing is recorded.
        pulled["audited"] = audit(
            settings, "admin backup-pull", True, {"archive": args.name, "sha256": pulled["sha256"]}
        )
        print(json.dumps(pulled, indent=2))
        return 0
    if cmd == "backup-offsite-check":
        report = Offsite(settings).check()
        print(json.dumps(report, indent=2, default=str))
        return 0 if report["ok"] else 1
    if cmd == "backup-prune":
        policy = Policy(args.keep_last, args.keep_daily, args.keep_weekly, args.keep_monthly)
        report = prune(Path(args.directory), policy, confirm=args.confirm)
        if args.confirm:
            report["audited"] = audit(
                settings,
                "admin backup-prune",
                True,
                {"deleted": len(report["deleted"]), "kept": len(report["kept"])},
            )
        print(json.dumps(report, indent=2))
        return 0
    report = check_deployment(settings, objects=args.objects)
    report["audited"] = audit(
        settings, "admin recovery-check", report["ok"], {"objects": args.objects}
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1

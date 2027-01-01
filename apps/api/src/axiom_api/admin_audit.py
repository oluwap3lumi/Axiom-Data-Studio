"""ADR-029 ``axiom-admin`` audit commands.

uv run axiom-admin audit-verify [--public-key B64] [--segments] [--report FILE]
uv run axiom-admin audit-verify --archive DIR --public-key B64     # no database needed
uv run axiom-admin audit-checkpoint                                # hourly (systemd timer)
uv run axiom-admin audit-export DIR [--from-database]
uv run axiom-admin audit-purge [--older-than-days N] [--confirm]

Each prints JSON. Exit 0: verified or done; 1: a check failed (tampering, missing events,
untrusted or mismatching checkpoints, external copy not made); 2: unusable input or
configuration.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from axiom_api.settings import Settings
from axiom_engine.errors import EngineError

COMMANDS = ("audit-verify", "audit-checkpoint", "audit-export", "audit-purge")
HOME_HELP = "workspace (default: AXIOM_HOME or ./.axiom)"
KEY_HELP = "trust checkpoints signed by this base64 Ed25519 public key (repeatable)"
_FAILED = frozenset(
    {
        "audit_chain_broken",
        "audit_checkpoint_untrusted",
        "audit_checkpoint_invalid",
        "offsite_corrupt",
        "offsite_unlocked",
        "offsite_unencrypted",
        "offsite_unsafe",
        "offsite_unavailable",
        "offsite_incomplete",
    }
)


def add_parsers(sub: Any) -> None:
    home = {"help": HOME_HELP}
    v = sub.add_parser(
        "audit-verify",
        help="check the audit chain, signed checkpoints and the external copy (ADR-029)",
    )
    v.add_argument("--public-key", action="append", default=[], help=KEY_HELP)
    v.add_argument(
        "--external",
        choices=("auto", "on", "off"),
        default="auto",
        help="compare with the external copy (auto: when AXIOM_AUDIT_S3_BUCKET is set)",
    )
    v.add_argument(
        "--segments", action="store_true", help="also download and check every external segment"
    )
    v.add_argument("--archive", help="verify an exported directory instead, without a database")
    v.add_argument("--report", help="also write a signed report to this new file (audit key)")
    v.add_argument("--home", **home)
    c = sub.add_parser(
        "audit-checkpoint",
        help="sign the audit chain's head and copy it to the external destination",
    )
    c.add_argument("--home", **home)
    e = sub.add_parser(
        "audit-export", help="write checkpoints and event segments to a new directory"
    )
    e.add_argument("directory")
    e.add_argument(
        "--from-database",
        action="store_true",
        help="regenerate from the database even when an external copy is configured",
    )
    e.add_argument("--home", **home)
    p = sub.add_parser(
        "audit-purge",
        help="remove old audit events already kept externally (dry run by default)",
    )
    p.add_argument(
        "--older-than-days",
        type=int,
        help="default AXIOM_AUDIT_RETENTION_DAYS; at least 30",
    )
    p.add_argument("--confirm", action="store_true", help="really delete (audited)")
    p.add_argument("--home", **home)


def run(settings: Settings, cmd: str, args: argparse.Namespace) -> int:
    try:
        return _run(settings, cmd, args)
    except EngineError as exc:
        if cmd in ("audit-checkpoint", "audit-verify"):
            _record(settings, cmd, "failed", {"error": exc.code})
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 1 if exc.code in _FAILED else 2


def _offsite(settings: Settings, wanted: str = "auto") -> Any:
    from axiom_api.backup_offsite import Offsite  # noqa: PLC0415

    if wanted == "off" or (wanted == "auto" and not settings.audit_external):
        return None
    return Offsite(settings, kind="audit")


def _has_database(settings: Settings) -> bool:
    return bool(settings.database_url) or settings.database_path.is_file()


def _record(settings: Settings, cmd: str, outcome: str, details: dict[str, Any]) -> None:
    """Maintenance result for monitoring (``ops_runs``); never fails the command."""
    from axiom_api.fleet import record_ops_run  # noqa: PLC0415
    from axiom_api.persistence.db import utcnow  # noqa: PLC0415

    if _has_database(settings):
        task = cmd.replace("-", "_")
        record_ops_run(settings, task, outcome, utcnow(), details)


def _run(settings: Settings, cmd: str, args: argparse.Namespace) -> int:
    from axiom_api import audit_trail  # noqa: PLC0415
    from axiom_api.backup import private_dir, work_root  # noqa: PLC0415

    if cmd == "audit-verify" and args.archive:
        trusted = audit_trail.trusted_keys(settings, args.public_key)
        report = audit_trail.verify_archive(Path(args.archive), trusted)
        return _finish(settings, report, args.report)
    if not _has_database(settings):
        print(f"error: no_workspace: no metadata database in {settings.home}", file=sys.stderr)
        return 2
    from axiom_api.persistence.db import engine_for, make_session_factory  # noqa: PLC0415

    engine = engine_for(settings, "admin")
    factory = make_session_factory(engine)
    try:
        with private_dir(work_root(settings), ".axiom-audit-") as work:
            if cmd == "audit-verify":
                return _verify(settings, factory, args, work)
            if cmd == "audit-checkpoint":
                return _checkpoint(settings, factory, work)
            if cmd == "audit-export":
                return _export(settings, factory, args, work)
            return _purge(settings, factory, args)
    finally:
        engine.dispose()


def _verify(settings: Settings, factory: Any, args: argparse.Namespace, work: Path) -> int:
    from axiom_api import audit_trail  # noqa: PLC0415
    from axiom_api.persistence.db import session_scope  # noqa: PLC0415

    trusted = audit_trail.trusted_keys(settings, args.public_key)
    offsite = _offsite(settings, args.external)
    with session_scope(factory, write=False) as s:
        report = audit_trail.verify(
            settings, s, trusted, offsite=offsite, segments=args.segments, work=work
        )
    report["external_checked"] = offsite is not None
    _record(
        settings,
        "audit-verify",
        "ok" if report["ok"] else "failed",
        {
            "events": report["events"],
            "first_bad_seq": report["first_bad_seq"],
            "problems": len(report["problems"]),
            "checkpoints": report["checkpoints"]["database"],
            "external": report["external_checked"],
        },
    )
    _audit(
        factory,
        "audit-verify",
        "ok" if report["ok"] else "failed",
        {
            "events": report["events"],
            "problems": len(report["problems"]),
            "external": report["external_checked"],
        },
    )
    return _finish(settings, report, args.report)


def _finish(settings: Settings, report: dict[str, Any], out: str | None) -> int:
    """Print the report; with ``out``, also write it signed by the audit key to a new,
    owner-only file (verification evidence that cannot be edited unnoticed)."""
    if out:
        from axiom_api import audit_trail  # noqa: PLC0415
        from axiom_engine import keyfiles  # noqa: PLC0415

        signer = audit_trail.load_audit_signer(settings)
        envelope = signer.sign({"subject": "audit-verification", "report": report})
        text = json.dumps(envelope, indent=2, sort_keys=True, default=str) + "\n"
        if not keyfiles.create_private(Path(out), text):
            raise EngineError("report_exists", "The report file already exists; nothing written.")
        report = {**report, "report": {"file": out, "key_id": signer.key_id}}
    print(json.dumps(report, indent=2, default=str))
    return 0 if report["ok"] else 1


def _audit(factory: Any, cmd: str, outcome: str, target: dict[str, Any]) -> None:
    from axiom_api.auth.audit import cli_event, record_safely  # noqa: PLC0415

    record_safely(factory, cli_event(cmd, outcome, target))


def _checkpoint(settings: Settings, factory: Any, work: Path) -> int:
    """Sign the head, then bring the external copy up to date. A failed copy leaves the
    checkpoint in the database; the next run copies it (and fails until it can)."""
    from axiom_api import audit_trail  # noqa: PLC0415

    signer = audit_trail.load_audit_signer(settings)
    offsite = _offsite(settings)
    if settings.server_mode and offsite is None:
        print(
            "warning: no external audit destination (AXIOM_AUDIT_S3_BUCKET): checkpoints "
            "kept only in the database cannot reveal a replaced database",
            file=sys.stderr,
        )
    if offsite is not None:
        check = offsite.check()
        if not check["ok"] or not check["object_lock"]:
            problems = check["problems"] or ["the bucket has no Object Lock"]
            raise EngineError("offsite_unsafe", "; ".join(problems))
    created = audit_trail.create_checkpoint(settings, factory, signer, work)
    synced = audit_trail.sync_external(factory, offsite, work) if offsite is not None else None
    out = {"ok": True, "created": created, "external": synced}
    details = {
        "checkpoint": created["checkpoint"] if created else None,
        "events": created["events"] if created else 0,
        "copied": len(synced["copied"]) if synced else None,
    }
    _record(settings, "audit-checkpoint", "ok", details)
    if created:  # recorded after the checkpoint, so it is in the next one
        _audit(factory, "audit-checkpoint", "ok", details)
    print(json.dumps(out, indent=2))
    return 0


def _export(settings: Settings, factory: Any, args: argparse.Namespace, work: Path) -> int:
    from axiom_api import audit_trail  # noqa: PLC0415

    offsite = None if args.from_database else _offsite(settings)
    out = audit_trail.export(factory, offsite, Path(args.directory), work)
    _audit(factory, "audit-export", "ok", {"files": out["files"], "source": out["source"]})
    print(json.dumps(out, indent=2))
    return 0


def _purge(settings: Settings, factory: Any, args: argparse.Namespace) -> int:
    """Retention: remove events older than N days, only up to a checkpoint that is signed,
    trusted and stored externally (with its segment), so nothing is lost as evidence.
    Needs the owner's connection (``AXIOM_DATABASE_MIGRATION_URL``) on PostgreSQL: the API
    and runner roles cannot delete audit events."""
    from axiom_api import audit_trail  # noqa: PLC0415
    from axiom_api.persistence.db import migration_engine_for, session_scope  # noqa: PLC0415

    days = args.older_than_days or settings.audit_retention_days
    if not days:
        raise EngineError(
            "audit_retention_off",
            "AXIOM_AUDIT_RETENTION_DAYS is 0 (keep forever); pass --older-than-days.",
        )
    if days < 30:
        raise EngineError("audit_retention_short", "Keep audit events for at least 30 days.")
    offsite = _offsite(settings)
    if offsite is None:
        raise EngineError(
            "audit_purge_unsafe",
            "Events are removed only after they are kept externally; set AXIOM_AUDIT_S3_*.",
        )
    trusted = audit_trail.trusted_keys(settings)
    with session_scope(factory, write=False) as s:
        plan = audit_trail.purge_plan(s, offsite, trusted, days)
    result: dict[str, Any] = {**plan, "confirmed": args.confirm, "deleted": 0}
    boundary = plan["purge_through"]
    if args.confirm and boundary and plan["events"]:
        engine = migration_engine_for(settings)
        try:
            result["deleted"] = audit_trail.purge(engine, int(boundary["event_seq"]))
        finally:
            engine.dispose()
        _audit(
            factory,
            "audit-purge",
            "ok",
            {
                "through_event": boundary["event_seq"],
                "checkpoint": boundary["checkpoint"],
                "deleted": result["deleted"],
                "days": days,
            },
        )
    print(json.dumps(result, indent=2))
    if not args.confirm:
        print("dry run: nothing deleted; add --confirm", file=sys.stderr)
    return 0

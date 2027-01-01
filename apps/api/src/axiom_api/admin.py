"""``axiom-admin``: workspace administration (backup, verify, restore, audit check).

uv run axiom-admin backup  backups/axiom-2026-12-01.zip   [--home .axiom]
uv run axiom-admin verify  backups/axiom-2026-12-01.zip   # or a workflow export zip, or
uv run axiom-admin verify  report.html --signature report.html.sig.json [--public-key B64]
uv run axiom-admin signing-key                     # this deployment's public signing key
uv run axiom-admin restore backups/axiom-2026-12-01.zip --home D:/axiom-restored
uv run axiom-admin backup-keygen backup-identity.key   # ADR-020: prints the public key
uv run axiom-admin verify  backups/axiom.zip.enc --identity backup-identity.key
uv run axiom-admin audit-verify [--home .axiom]   # exit 1 if the audit hash chain is broken
uv run axiom-admin backup /var/backups/axiom --push   # ADR-028: dated name, signed, off-site
uv run axiom-admin restore axiom-backup-….zip.enc --identity KEY --home DIR   # trusted only
uv run axiom-admin recovery-check [--objects full|head|none]   # after a restore
uv run axiom-admin pools                          # worker pools, their projects and queues
uv run axiom-admin set-pool <project id> <pool>   # move a project (and its queued jobs)
uv run axiom-admin users | admins                 # ADR-022: accounts and administrator grants
uv run axiom-admin user-disable <user id>         # also ends all of its sessions
uv run axiom-admin user-enable | sessions-revoke | admin-grant | admin-revoke <user id>
uv run axiom-admin project-owner <project id> <user id>   # first owner of an ownerless project
uv run axiom-admin database-check [--migration-role]  # ADR-023: role, TLS, extensions, schema
uv run axiom-admin storage-check [--other-bucket NAME]   # ADR-024: bucket exposure, encryption
uv run axiom-admin storage-orphans | storage-delete-orphans [--older-than-days N] [--confirm]
uv run axiom-admin keygen secrets|signing [--out FILE]   # ADR-025: secrets and key lifecycle
uv run axiom-admin secrets-check | secrets-rekey | signatures-resign | keys-escrow | keys-recover
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from axiom_api.backup import create_backup, restore_backup, verify_backup
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="axiom-admin", description="Axiom workspace administration")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="consistent backup of metadata + referenced artifacts")
    b.add_argument(
        "archive", help="new archive file, or a directory for axiom-backup-<UTC>.zip[.enc]"
    )
    b.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    b.add_argument(
        "--push", action="store_true", help="then copy it to the off-site bucket (ADR-028)"
    )
    v = sub.add_parser(
        "verify",
        help="check a backup, a workflow export or a downloaded artifact and its signature",
    )
    v.add_argument("archive")
    v.add_argument("--signature", help="detached signature (from /artifacts/{id}/signature)")
    v.add_argument(
        "--public-key",
        action="append",
        default=[],
        help="trust this base64 Ed25519 public key too (repeatable)",
    )
    v.add_argument(
        "--require-signature",
        action="store_true",
        help="exit 1 unless the file is signed by a trusted key",
    )
    v.add_argument("--home", help="workspace whose signing key is trusted")
    v.add_argument("--identity", help=IDENTITY_HELP)
    k = sub.add_parser("signing-key", help="print this deployment's public signing key")
    k.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    r = sub.add_parser(
        "restore", help="restore into an EMPTY directory (and EMPTY database in server mode)"
    )
    r.add_argument("archive")
    r.add_argument("--home", required=True)
    r.add_argument("--identity", help=IDENTITY_HELP)
    r.add_argument(
        "--public-key",
        action="append",
        default=[],
        help="trust this base64 Ed25519 public key (the backed-up deployment's; repeatable)",
    )
    r.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="accept a backup that is unsigned (before P8.5) or signed by an untrusted key",
    )
    r.add_argument(
        "--objects",
        choices=("full", "head", "none"),
        default="full",
        help="after restoring, re-read every object (full), compare stored checksums (head)",
    )
    g = sub.add_parser(
        "backup-keygen",
        help="create a private key for encrypted backups (keep it offline); prints the public key",
    )
    g.add_argument("identity_file")
    a = sub.add_parser("audit-verify", help="check the audit log's hash chain (server mode)")
    a.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    pl = sub.add_parser("pools", help="list worker pools with their projects and queued jobs")
    pl.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    sp = sub.add_parser("set-pool", help="move a project and its queued jobs to a worker pool")
    sp.add_argument("project_id")
    sp.add_argument("pool")
    sp.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    for name, help_text in (
        ("users", "list accounts: e-mail, verified, disabled, administrator, live sessions"),
        ("admins", "list administrator grants and whether each is in effect"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    for name, help_text in (
        ("user-disable", "disable an account and end all of its sessions"),
        ("user-enable", "allow a disabled account to sign in again"),
        ("sessions-revoke", "end all sessions of an account (sign it out everywhere)"),
        ("admin-grant", "make an account an administrator (its verified e-mail must be listed)"),
        ("admin-revoke", "remove an account's administrator grant"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("user_id")
        cmd.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    dc = sub.add_parser(
        "database-check",
        help="PostgreSQL: report the role's privileges, TLS, extensions and schema (ADR-023)",
    )
    dc.add_argument(
        "--migration-role",
        action="store_true",
        help="check AXIOM_DATABASE_MIGRATION_URL's role (the owner) instead of the app's",
    )
    po = sub.add_parser("project-owner", help="give a project that has no owner its first owner")
    po.add_argument("project_id")
    po.add_argument("user_id")
    po.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    from axiom_api import admin_accounts, admin_backup, admin_keys, admin_storage  # noqa: PLC0415

    admin_storage.add_parsers(sub)
    admin_keys.add_parsers(sub)
    admin_backup.add_parsers(sub)
    args = p.parse_args(argv)
    admin_backup.cleanup_on_sigterm()  # plaintext staging is removed when the run is stopped
    if args.cmd in admin_backup.COMMANDS:
        return admin_backup.run(_settings(args.home), args.cmd, args)
    if args.cmd in admin_accounts.COMMANDS:
        return admin_accounts.run(_settings(args.home), args.cmd, args)
    if args.cmd in admin_storage.COMMANDS:
        return admin_storage.run(_settings(args.home), args.cmd, args)
    if args.cmd in admin_keys.COMMANDS:
        return admin_keys.run(_settings(args.home), args.cmd, args)
    if args.cmd == "audit-verify":
        return _audit_verify(_settings(args.home))
    if args.cmd == "database-check":
        return _database_check(Settings.from_env(), migration=args.migration_role)
    if args.cmd in ("pools", "set-pool"):
        return _pools(_settings(args.home), args)
    if args.cmd == "signing-key":
        return _signing_key(_settings(args.home))
    if args.cmd == "backup-keygen":
        return _backup_keygen(Path(args.identity_file))
    try:
        if args.cmd == "backup":
            return _backup(_settings(args.home), Path(args.archive), push=args.push)
        if args.cmd == "verify":
            return _verify(args)
        m = restore_backup(
            Path(args.archive),
            _settings(args.home),
            _identity(args),
            public_keys=args.public_key,
            allow_unsigned=args.allow_unsigned,
            objects=args.objects,
        )
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 1 if exc.code in _INTEGRITY_CODES else 2
    check = m["verification"]
    print(
        json.dumps(
            {
                "ok": check["ok"],
                "restored_schema_revision": m["restored_schema_revision"],
                "backup_created_at": m.get("created_at"),
                "signature_trusted": m["signature_trusted"],
                "signature": m["signature_reason"],
                "counts": m["counts"],
                "verification": check,
                "recovery": m.get("recovery"),
                "audited": m["audited"],
            },
            indent=2,
        )
    )
    if not check["ok"]:
        print(
            "error: restore_check_failed: the restored deployment failed its checks; do not "
            "use it (see verification.problems)",
            file=sys.stderr,
        )
        return 1
    return 0


# Exit 1: the archive is damaged, tampered with or not trusted; exit 2: unusable input.
_INTEGRITY_CODES = frozenset(
    {
        "backup_corrupt",
        "backup_signature_invalid",
        "backup_signature_required",
        "backup_unsafe",
        "backup_incomplete",
        "backup_wrong_key",
    }
)


def _backup(settings: Settings, archive: Path, *, push: bool = False) -> int:
    """ADR-027: the outcome is recorded for monitoring (``axiom_ops_last_run_*``); ADR-028:
    and in the audit log, and the archive is optionally copied off-site."""
    from axiom_api import admin_backup  # noqa: PLC0415
    from axiom_api.fleet import record_ops_run  # noqa: PLC0415
    from axiom_api.persistence.db import utcnow  # noqa: PLC0415
    from axiom_api.recovery import audit  # noqa: PLC0415

    started = utcnow()
    try:
        rep = create_backup(settings, archive)
    except Exception as exc:
        reason = exc.code if isinstance(exc, EngineError) else type(exc).__name__
        record_ops_run(settings, "backup", "failed", started, {"error": reason})
        audit(settings, "admin backup", False, {"error": reason})
        raise
    record_ops_run(
        settings,
        "backup",
        "ok",
        started,
        {"bytes": rep.bytes, "files": rep.files, "encrypted": bool(rep.encrypted_for)},
    )
    audited = audit(
        settings,
        "admin backup",
        True,
        {
            "archive": rep.path.name,
            "archive_sha256": rep.archive_sha256,
            "bytes": rep.archive_bytes,
            "encrypted_for": rep.encrypted_for,
        },
    )
    out: dict[str, Any] = {
        "archive": str(rep.path),
        "signature": str(rep.signature_path),
        "archive_sha256": rep.archive_sha256,
        "archive_bytes": rep.archive_bytes,
        "created_at": rep.created_at,
        "schema_revision": rep.schema_revision,
        "files": rep.files,
        "bytes": rep.bytes,
        "counts": rep.counts,
        "encrypted_for": rep.encrypted_for,
        "restore_needs": (rep.recovery or {}).get("restore_needs"),
        "audited": audited,
    }
    status = 0
    if push:
        result, status = admin_backup.push(settings, rep.path)
        out["offsite"] = result
    print(json.dumps(out, indent=2))
    return status


def _verify(args: argparse.Namespace) -> int:
    """Exit 0: checksums match and any signature is valid (trusted or not, reported).
    Exit 1: content or signature does not match, or ``--require-signature`` and the file is
    not signed by a trusted key. Exit 2: unreadable or unsafe input."""
    from axiom_api import signing  # noqa: PLC0415

    path = Path(args.archive)
    if not path.is_file():
        raise EngineError("not_found", "No such file.")
    trusted = signing.trusted_keys(_settings(args.home), args.public_key)
    if args.signature:
        try:
            envelope = json.loads(Path(args.signature).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EngineError("signature_malformed", "The signature file is unreadable.") from exc
        out: dict[str, Any] = {
            "kind": "artifact",
            **signing.verify_detached(path, envelope, trusted),
        }
        ok = bool(out["content_matches"]) and bool(out["signature_valid"])
    elif _is_backup(path):
        from axiom_api.backup import signature_verdict, work_root  # noqa: PLC0415
        from axiom_api.fleet import record_ops_run  # noqa: PLC0415
        from axiom_api.persistence.db import utcnow  # noqa: PLC0415
        from axiom_api.recovery import audit  # noqa: PLC0415

        settings = _settings(args.home)
        started = utcnow()
        try:
            m = verify_backup(path, trusted, _identity(args), work_dir=work_root(settings))
        except EngineError as exc:
            record_ops_run(settings, "backup_verify", "failed", started, {"error": exc.code})
            audit(settings, "admin backup-verify", False, {"archive": path.name, "error": exc.code})
            print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
            return 1 if exc.code in _INTEGRITY_CODES else 2
        trusted_ok, reason = signature_verdict(m)
        ok = trusted_ok or not args.require_signature
        if m["contents_checked"]:  # a check of the ciphertext alone is not a verification
            record_ops_run(
                settings,
                "backup_verify",
                "ok" if ok else "failed",
                started,
                {"files": len(m["files"]), "signature_verified": trusted_ok},
            )
        audited = audit(
            settings,
            "admin backup-verify",
            ok,
            {
                "archive": path.name,
                "contents_checked": m["contents_checked"],
                "signature_trusted": trusted_ok,
            },
        )
        out = {
            "kind": "backup",
            "contents_checked": m["contents_checked"],
            "schema_revision": m["schema_revision"],
            "created_at": m.get("created_at"),
            "counts": m["counts"],
            "files": len(m["files"]),
            "archive_signature": m["archive_signature"],
            "signature": m["signature"],
            "signature_trusted": trusted_ok,
            "signature_reason": reason,
            "encrypted_for": m["encrypted_for"],
            "recovery": m.get("recovery"),
            "audited": audited,
        }
        out["ok"] = ok
        print(json.dumps(out, indent=2))
        return 0 if ok else 1
    else:
        try:
            sig = signing.verify_zip(path, trusted)
        except (zipfile.BadZipFile, json.JSONDecodeError, KeyError) as exc:
            raise EngineError("invalid_file", "Not a readable Axiom zip archive.") from exc
        out = {"kind": "workflow_export", "signature": sig}
        ok = not sig["signed"] or (bool(sig["signature_valid"]) and bool(sig["content_matches"]))
    sig = out.get("signature", out)
    if args.require_signature and not sig.get("verified"):
        ok = False
    out["ok"] = ok
    print(json.dumps(out, indent=2))
    return 0 if ok else 1


IDENTITY_HELP = (
    "private key file for an encrypted backup (default: AXIOM_BACKUP_IDENTITY_FILE); "
    "see axiom-admin backup-keygen"
)


def _identity(args: argparse.Namespace) -> Any:
    from axiom_api import backup_crypto  # noqa: PLC0415

    raw = getattr(args, "identity", None) or os.environ.get("AXIOM_BACKUP_IDENTITY_FILE")
    return backup_crypto.load_identity(Path(raw)) if raw else None


def _backup_keygen(path: Path) -> int:
    from axiom_api import backup_crypto  # noqa: PLC0415

    try:
        home = Path(os.environ.get("AXIOM_HOME") or (Path.cwd() / ".axiom")).resolve()
        if path.resolve().is_relative_to(home):
            raise EngineError(
                "key_inside_workspace",
                "Keep the backup identity outside AXIOM_HOME (ADR-025): offline, apart from "
                "the backups it opens.",
            )
        public = backup_crypto.generate_identity(path)
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "identity_file": str(path),
                "public_key": public,
                "recipient": backup_crypto.key_id(base64.b64decode(public)),
                "next": "set AXIOM_BACKUP_RECIPIENT to public_key on backup hosts; keep the "
                "identity file offline: without it the backups cannot be restored",
            },
            indent=2,
        )
    )
    return 0


def _is_backup(path: Path) -> bool:
    from axiom_api import backup_crypto  # noqa: PLC0415

    if backup_crypto.is_encrypted(path):
        return True
    try:
        with zipfile.ZipFile(path) as zf:
            if "manifest.json" not in zf.namelist():
                return False
            return bool(json.loads(zf.read("manifest.json")).get("format") == "axiom-backup")
    except (zipfile.BadZipFile, json.JSONDecodeError, AttributeError):
        return False


def _signing_key(settings: Settings) -> int:
    from axiom_api import signing  # noqa: PLC0415

    try:
        signer = signing.load_signer(settings, create=False)
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {"algorithm": "ed25519", "key_id": signer.key_id, "public_key": signer.public_b64},
            indent=2,
        )
    )
    return 0


def _settings(home: str | None) -> Settings:
    """AXIOM_* settings, with the workspace directory overridden by ``--home``."""
    settings = Settings.from_env()
    return replace(settings, home=Path(home).resolve()) if home else settings


def _pools(settings: Settings, args: argparse.Namespace) -> int:
    from axiom_api.auth.audit import Event, record  # noqa: PLC0415
    from axiom_api.persistence.db import (  # noqa: PLC0415
        engine_for,
        make_session_factory,
        session_scope,
    )
    from axiom_api.services.pools import list_pools, set_project_pool  # noqa: PLC0415

    if not settings.database_url and not settings.database_path.is_file():
        print(f"error: no_workspace: no metadata database in {settings.home}", file=sys.stderr)
        return 2
    engine = engine_for(settings, "admin")
    factory = make_session_factory(engine)
    try:
        if args.cmd == "pools":
            with session_scope(factory, write=False) as s:
                rows = list_pools(s)
            print(json.dumps([r.__dict__ for r in rows], indent=2))
            return 0
        with session_scope(factory) as s:
            change = set_project_pool(s, args.project_id, args.pool)
        record(
            factory,
            Event(
                action="admin set-pool",
                outcome="ok",
                status=200,
                project_id=change.project_id,
                target={
                    "pool": change.pool,
                    "previous": change.previous,
                    "moved_jobs": change.moved_jobs,
                },
            ),
        )
        print(json.dumps(change.__dict__, indent=2))
        return 0
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    finally:
        engine.dispose()


def _database_check(settings: Settings, *, migration: bool) -> int:
    """Print what the configured PostgreSQL role may do; exit 1 if it may do too much."""
    from axiom_api.persistence.db import engine_for, migration_engine_for  # noqa: PLC0415
    from axiom_api.persistence.migrate import current_revision, head_revision  # noqa: PLC0415
    from axiom_api.persistence.pg_roles import inspect_role, role_problems  # noqa: PLC0415

    if not settings.database_url:
        print("error: not_postgresql: AXIOM_DATABASE_URL is not set", file=sys.stderr)
        return 2
    if migration and not settings.database_migration_url:
        print("error: no_migration_url: AXIOM_DATABASE_MIGRATION_URL is not set", file=sys.stderr)
        return 2
    engine = migration_engine_for(settings) if migration else engine_for(settings, "admin")
    try:
        with engine.connect() as conn:
            report = inspect_role(conn)
            conn.rollback()
        revision = current_revision(engine)
    except Exception as exc:  # noqa: BLE001 - the cause is for the operator at this terminal
        cause = getattr(exc, "orig", None) or exc.__cause__ or exc
        print(
            f"error: database_unavailable: {type(cause).__name__}: {str(cause)[:300]}",
            file=sys.stderr,
        )
        return 2
    finally:
        engine.dispose()
    separated = not migration and settings.database_migrations == "external"
    report.problems = role_problems(report, separated=separated)
    if report.tls is False:
        report.problems.append("The connection is not encrypted (pg_stat_ssl reports no TLS).")
    head = head_revision()
    if revision != head:
        report.problems.append(f"The schema is at revision {revision or 'none'}, not {head}.")
    out = {
        "checked": "migration role" if migration else "application role",
        "migrations": settings.database_migrations,
        "schema_revision": revision,
        "required_revision": head,
        **report.as_dict(),
    }
    print(json.dumps(out, indent=2))
    return 1 if report.problems else 0


def _audit_verify(settings: Settings) -> int:
    from axiom_api.auth.audit import verify_chain  # noqa: PLC0415
    from axiom_api.persistence.db import engine_for, make_session_factory  # noqa: PLC0415

    if not settings.database_url and not settings.database_path.is_file():
        print(f"error: no_workspace: no metadata database in {settings.home}", file=sys.stderr)
        return 2
    from axiom_api.fleet import record_ops_run  # noqa: PLC0415
    from axiom_api.persistence.db import utcnow  # noqa: PLC0415

    started = utcnow()
    engine = engine_for(settings, "admin")
    try:
        with make_session_factory(engine)() as session:
            check = verify_chain(session)
    except Exception as exc:
        record_ops_run(settings, "audit_verify", "failed", started, {"error": type(exc).__name__})
        raise
    finally:
        engine.dispose()
    record_ops_run(
        settings,
        "audit_verify",
        "ok" if check.ok else "failed",
        started,
        {"events": check.events, "first_bad_seq": check.first_bad_seq},
    )
    print(
        json.dumps(
            {"ok": check.ok, "events": check.events, "first_bad_seq": check.first_bad_seq},
            indent=2,
        )
    )
    return 0 if check.ok else 1


if __name__ == "__main__":
    sys.exit(main())

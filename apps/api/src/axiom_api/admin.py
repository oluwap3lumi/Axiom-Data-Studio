"""``axiom-admin``: workspace administration (backup, verify, restore, audit check).

uv run axiom-admin backup  backups/axiom-2026-12-01.zip   [--home .axiom]
uv run axiom-admin verify  backups/axiom-2026-12-01.zip
uv run axiom-admin restore backups/axiom-2026-12-01.zip --home D:/axiom-restored
uv run axiom-admin audit-verify [--home .axiom]   # exit 1 if the audit hash chain is broken
uv run axiom-admin pools                          # worker pools, their projects and queues
uv run axiom-admin set-pool <project id> <pool>   # move a project (and its queued jobs)
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from axiom_api.backup import create_backup, restore_backup, verify_backup
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="axiom-admin", description="Axiom workspace administration")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="consistent backup of metadata + referenced artifacts")
    b.add_argument("archive")
    b.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    v = sub.add_parser("verify", help="check an archive's manifest and checksums")
    v.add_argument("archive")
    r = sub.add_parser(
        "restore", help="restore into an EMPTY directory (and EMPTY database in server mode)"
    )
    r.add_argument("archive")
    r.add_argument("--home", required=True)
    a = sub.add_parser("audit-verify", help="check the audit log's hash chain (server mode)")
    a.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    pl = sub.add_parser("pools", help="list worker pools with their projects and queued jobs")
    pl.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    sp = sub.add_parser("set-pool", help="move a project and its queued jobs to a worker pool")
    sp.add_argument("project_id")
    sp.add_argument("pool")
    sp.add_argument("--home", help="workspace (default: AXIOM_HOME or ./.axiom)")
    args = p.parse_args(argv)
    if args.cmd == "audit-verify":
        return _audit_verify(_settings(args.home))
    if args.cmd in ("pools", "set-pool"):
        return _pools(_settings(args.home), args)
    try:
        if args.cmd == "backup":
            rep = create_backup(_settings(args.home), Path(args.archive))
            print(
                json.dumps(
                    {
                        "archive": str(rep.path),
                        "schema_revision": rep.schema_revision,
                        "files": rep.files,
                        "bytes": rep.bytes,
                        "counts": rep.counts,
                    },
                    indent=2,
                )
            )
        elif args.cmd == "verify":
            m = verify_backup(Path(args.archive))
            print(
                json.dumps(
                    {
                        "ok": True,
                        "schema_revision": m["schema_revision"],
                        "counts": m["counts"],
                        "files": len(m["files"]),
                    },
                    indent=2,
                )
            )
        else:
            m = restore_backup(Path(args.archive), _settings(args.home))
            print(
                json.dumps(
                    {
                        "ok": True,
                        "restored_schema_revision": m["restored_schema_revision"],
                        "counts": m["counts"],
                    },
                    indent=2,
                )
            )
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 2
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
    engine = engine_for(settings)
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


def _audit_verify(settings: Settings) -> int:
    from axiom_api.auth.audit import verify_chain  # noqa: PLC0415
    from axiom_api.persistence.db import engine_for, make_session_factory  # noqa: PLC0415

    if not settings.database_url and not settings.database_path.is_file():
        print(f"error: no_workspace: no metadata database in {settings.home}", file=sys.stderr)
        return 2
    engine = engine_for(settings)
    try:
        with make_session_factory(engine)() as session:
            check = verify_chain(session)
    finally:
        engine.dispose()
    print(
        json.dumps(
            {"ok": check.ok, "events": check.events, "first_bad_seq": check.first_bad_seq},
            indent=2,
        )
    )
    return 0 if check.ok else 1


if __name__ == "__main__":
    sys.exit(main())

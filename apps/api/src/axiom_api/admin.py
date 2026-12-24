"""``axiom-admin``: workspace administration (backup, verify, restore, audit check).

uv run axiom-admin backup  backups/axiom-2026-12-01.zip   [--home .axiom]
uv run axiom-admin verify  backups/axiom-2026-12-01.zip
uv run axiom-admin restore backups/axiom-2026-12-01.zip --home D:/axiom-restored
uv run axiom-admin audit-verify [--home .axiom]   # exit 1 if the audit hash chain is broken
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
    args = p.parse_args(argv)
    if args.cmd == "audit-verify":
        return _audit_verify(_settings(args.home))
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

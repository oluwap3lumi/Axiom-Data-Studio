"""``axiom-admin``: workspace administration (backup, verify, restore).

uv run axiom-admin backup  backups/axiom-2026-12-01.zip   [--home .axiom]
uv run axiom-admin verify  backups/axiom-2026-12-01.zip
uv run axiom-admin restore backups/axiom-2026-12-01.zip --home D:/axiom-restored
"""

from __future__ import annotations

import argparse
import json
import sys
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
    r = sub.add_parser("restore", help="restore an archive into an EMPTY directory")
    r.add_argument("archive")
    r.add_argument("--home", required=True)
    args = p.parse_args(argv)
    try:
        if args.cmd == "backup":
            home = Path(args.home) if args.home else Settings.from_env().home
            rep = create_backup(home.resolve(), Path(args.archive))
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
            m = restore_backup(Path(args.archive), Path(args.home).resolve())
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


if __name__ == "__main__":
    sys.exit(main())

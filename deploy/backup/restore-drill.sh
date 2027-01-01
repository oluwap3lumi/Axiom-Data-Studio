#!/bin/sh
# Axiom restore drill (ADR-028): restore the newest off-site backup into a scratch environment,
# verify it, and report how long it took. Run it on a recovery-test machine, never on a
# production host, at least monthly and after every upgrade. Guide:
# docs/operations/backup-and-recovery.md, section "Restore drill".
#
# Environment:
#   DRILL_DIR                   empty scratch directory (the restored workspace goes in it)
#   AXIOM_BACKUP_S3_*           the off-site bucket, with READ-ONLY credentials
#   AXIOM_BACKUP_IDENTITY_FILE  the backup private key (brought from offline storage)
#   DRILL_PUBLIC_KEY            the production deployment's public signing key
#                               (axiom-admin signing-key on production)
#   For a server-mode drill, also an EMPTY scratch database (AXIOM_DATABASE_URL and
#   AXIOM_DATABASE_MIGRATION_URL) and a scratch bucket or prefix (AXIOM_S3_*); never
#   production's.
#   AXIOM_ADMIN                 axiom-admin to use (default: axiom-admin on PATH)
#   AXIOM_PYTHON                a Python 3 to read JSON (default: python3)
set -eu

work=${DRILL_DIR:?set DRILL_DIR to an empty scratch directory}
key=${DRILL_PUBLIC_KEY:?set DRILL_PUBLIC_KEY to the deployment public signing key}
: "${AXIOM_BACKUP_IDENTITY_FILE:?set AXIOM_BACKUP_IDENTITY_FILE to the backup private key}"
admin=${AXIOM_ADMIN:-axiom-admin}
py=${AXIOM_PYTHON:-python3}

if [ -e "$work" ] && [ -n "$(ls -A "$work")" ]; then
    echo "error: $work is not empty" >&2
    exit 2
fi
mkdir -p "$work/archives"
umask 077

name=$("$admin" backup-list | "$py" -c 'import json,sys; items=json.load(sys.stdin); print(items[0]["name"] if items else "")')
if [ -z "$name" ]; then
    echo "error: no backup found off-site" >&2
    exit 1
fi
echo "drill: newest off-site backup is $name"

start=$(date +%s)
"$admin" backup-pull "$name" "$work/archives" > "$work/pull.json"
fetched=$(date +%s)
"$admin" verify "$work/archives/$name" --require-signature --public-key "$key" > "$work/verify.json"
verified=$(date +%s)
"$admin" restore "$work/archives/$name" --home "$work/restored" --public-key "$key" \
    --objects full > "$work/restore.json"
restored=$(date +%s)

"$py" - "$work" "$name" "$start" "$fetched" "$verified" "$restored" <<'PY'
import json, sys
work, name, start, fetched, verified, restored = sys.argv[1], sys.argv[2], *map(int, sys.argv[3:])
r = json.load(open(f"{work}/restore.json"))
print(json.dumps({
    "drill": "ok" if r["ok"] else "failed",
    "archive": name,
    "backup_created_at": r.get("backup_created_at"),
    "seconds": {"download": fetched - start, "verify": verified - fetched,
                "restore_and_check": restored - verified, "total": restored - start},
    "counts": r["counts"],
    "objects_checked": r["verification"]["objects"]["checked"],
    "problems": r["verification"]["problems"],
}, indent=2))
sys.exit(0 if r["ok"] else 1)
PY

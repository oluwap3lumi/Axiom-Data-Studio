"""Workspace backup and restore (``axiom-admin backup|verify|restore``).

Backup:
* metadata is copied with SQLite's online backup API into a consistent snapshot (safe while
  the app runs; never a raw copy of the live WAL database);
* every blob referenced by an artifact *in that snapshot* is added (blobs are immutable,
  content-addressed and verified against their sha256 name while archiving);
* a manifest records the schema revision, entity counts and a sha256 for every file;
* secrets (the local service token and the model signing key), staging and logs are **not**
  included. Restored model versions keep their metadata, metrics and predictions, but their
  bundles only load where the original signing key is present (copy
  ``secrets/model_signing_key`` deliberately, as a secret); otherwise retrain them.

Restore (into an empty directory only): validates member paths and the manifest, verifies
every checksum, checks SQLite integrity, upgrades the schema if the backup is older, checks
that every referenced blob exists, then moves files into place. A new service token is
generated on first start.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from axiom_api import __version__
from axiom_api.persistence.db import make_engine
from axiom_api.persistence.migrate import current_revision, upgrade
from axiom_engine.errors import EngineError

FORMAT = "axiom-backup"
FORMAT_VERSION = 1
DB_NAME = "metadata.sqlite"
BLOB_RE = re.compile(r"^blobs/sha256/([0-9a-f]{2})/([0-9a-f]{62})$")
COUNT_TABLES = (
    "projects",
    "datasets",
    "dataset_versions",
    "artifacts",
    "workflows",
    "workflow_revisions",
    "runs",
    "node_runs",
    "profile_reports",
    "quality_reports",
    "analysis_results",
    "model_versions",
    "model_predictions",
    "qual_documents",
    "qual_codebooks",
    "qual_codebook_revisions",
    "qual_annotations",
    "qual_memos",
    "decision_models",
    "decision_model_revisions",
    "decision_runs",
    "decision_briefs",
    "reports",
    "report_renders",
    "schedules",
    "schedule_occurrences",
    "copilot_conversations",
    "copilot_messages",
    "copilot_actions",
)
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class BackupReport:
    path: Path
    schema_revision: str | None
    files: int
    bytes: int
    counts: dict[str, int]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _counts(db: Path) -> dict[str, int]:
    con = sqlite3.connect(db)
    try:
        out = {}
        for table in COUNT_TABLES:
            try:
                out[table] = int(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            except sqlite3.OperationalError:
                out[table] = 0
        return out
    finally:
        con.close()


def create_backup(home: Path, out: Path) -> BackupReport:
    db_path = home / DB_NAME
    if not db_path.exists():
        raise EngineError("no_workspace", "No Axiom metadata database found in the workspace.")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        snapshot = Path(tmp) / DB_NAME
        src = sqlite3.connect(db_path, timeout=30)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)  # consistent point-in-time copy, safe under concurrent writers
        finally:
            dst.close()
            src.close()
        con = sqlite3.connect(snapshot)
        try:
            locators = sorted({r[0] for r in con.execute("SELECT DISTINCT locator FROM artifacts")})
            revision = con.execute("SELECT version_num FROM alembic_version").fetchone()
        finally:
            con.close()
        files: list[dict[str, Any]] = [
            {"path": DB_NAME, "sha256": _sha256(snapshot), "size": snapshot.stat().st_size}
        ]
        partial = Path(tmp) / "backup.zip"
        with zipfile.ZipFile(partial, "w", allowZip64=True) as zf:
            zf.write(snapshot, DB_NAME, compress_type=zipfile.ZIP_DEFLATED)
            for loc in locators:
                m = BLOB_RE.match(loc)
                blob = home / loc
                if not m or not blob.is_file():
                    raise EngineError(
                        "backup_blob_missing", f"Referenced artifact content is missing: {loc}"
                    )
                digest = _sha256(blob)
                if digest != m.group(1) + m.group(2):
                    raise EngineError(
                        "backup_blob_corrupt", f"Artifact content failed checksum: {loc}"
                    )
                zf.write(blob, loc, compress_type=zipfile.ZIP_STORED)
                files.append({"path": loc, "sha256": digest, "size": blob.stat().st_size})
            manifest: dict[str, Any] = {
                "format": FORMAT,
                "format_version": FORMAT_VERSION,
                "created_at": dt.datetime.now(dt.UTC).isoformat(),
                "axiom_version": __version__,
                "schema_revision": revision[0] if revision else None,
                "counts": _counts(snapshot),
                "files": files,
                "excluded": [
                    "secrets/service_token",
                    "secrets/model_signing_key",
                    "staging/",
                    "logs/",
                ],
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
        partial.replace(out)  # atomic publish of the finished archive
    total = sum(int(f["size"]) for f in files)
    return BackupReport(out, manifest["schema_revision"], len(files), total, manifest["counts"])


def _read_manifest(zf: zipfile.ZipFile) -> dict[str, Any]:
    try:
        manifest: dict[str, Any] = json.loads(zf.read("manifest.json"))
    except (KeyError, json.JSONDecodeError) as exc:
        raise EngineError("backup_invalid", "The archive has no valid manifest.") from exc
    if manifest.get("format") != FORMAT or manifest.get("format_version") != FORMAT_VERSION:
        raise EngineError("backup_invalid", "Unsupported backup format.")
    return manifest


def verify_backup(archive: Path) -> dict[str, Any]:
    """Validate member names and every checksum without extracting."""
    with zipfile.ZipFile(archive) as zf:
        manifest = _read_manifest(zf)
        expected = {f["path"]: f for f in manifest["files"]}
        names = set(zf.namelist()) - {"manifest.json"}
        for name in names:
            if name != DB_NAME and not BLOB_RE.match(name):
                raise EngineError("backup_unsafe", f"Unexpected archive member: {name[:80]}")
        if names != set(expected):
            raise EngineError("backup_invalid", "Archive contents do not match the manifest.")
        for name, meta in expected.items():
            h = hashlib.sha256()
            size = 0
            with zf.open(name) as fh:
                while chunk := fh.read(_CHUNK):
                    h.update(chunk)
                    size += len(chunk)
            if h.hexdigest() != meta["sha256"] or size != meta["size"]:
                raise EngineError("backup_corrupt", f"Checksum mismatch for {name}.")
            m = BLOB_RE.match(name)
            if m and m.group(1) + m.group(2) != meta["sha256"]:
                raise EngineError(
                    "backup_corrupt", f"Blob name does not match its content: {name}."
                )
    return manifest


def restore_backup(archive: Path, home: Path) -> dict[str, Any]:
    if home.exists() and any(home.iterdir()):
        raise EngineError("restore_target_not_empty", "Restore only into an empty directory.")
    manifest = verify_backup(archive)
    home.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=home, prefix=".restore-"))
    try:
        with zipfile.ZipFile(archive) as zf:
            for meta in manifest["files"]:
                target = staging / meta["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(meta["path"]) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, _CHUNK)
        con = sqlite3.connect(staging / DB_NAME)
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise EngineError(
                    "backup_corrupt", "The metadata database failed its integrity check."
                )
            locators = {r[0] for r in con.execute("SELECT DISTINCT locator FROM artifacts")}
        finally:
            con.close()
        missing = [loc for loc in locators if not (staging / loc).is_file()]
        if missing:
            raise EngineError(
                "backup_incomplete", f"{len(missing)} referenced artifact(s) are missing."
            )
        for item in staging.iterdir():
            item.replace(home / item.name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    engine = make_engine(home / DB_NAME)
    try:
        upgrade(engine)  # bring an older backup up to the current schema
        revision = current_revision(engine)
    finally:
        engine.dispose()
    return {**manifest, "restored_schema_revision": revision}

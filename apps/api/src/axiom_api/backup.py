"""Workspace backup and restore (``axiom-admin backup|verify|restore``).

Backup:
* metadata is copied into a consistent snapshot, safe while the app runs: SQLite's online
  backup API (never a raw copy of the live WAL database), or, for PostgreSQL, every table read
  in one REPEATABLE READ, READ ONLY transaction into a SQLite file of the same schema. The
  archive format is the same either way, which is also how a local workspace moves to a
  server deployment (back up locally, restore with ``AXIOM_DATABASE_URL`` set);
* every blob referenced by an artifact *in that snapshot* is added (blobs are immutable,
  content-addressed and verified against their sha256 name while archiving);
* a manifest records the schema revision, entity counts and a sha256 for every file;
* ``manifest.sig.json`` signs the manifest's sha256 with the deployment's Ed25519 key
  (P8.5, ADR-017), so a verifier holding the public key can tell the archive came from this
  deployment unchanged. Older, unsigned archives still verify and restore;
* secrets (the local service token, the connector secrets key, and the model and artifact
  signing keys), staging and logs are **not** included. Restored model versions keep their
  metadata, metrics and predictions, but their bundles only load where the original model
  signing key is present (copy ``secrets/model_signing_key`` deliberately, as a secret);
  otherwise retrain them. Keep ``secrets/connector_key`` (or ``AXIOM_SECRETS_KEY``) with
  the same care, or stored connector secrets cannot be decrypted after a restore.

Restore (into an empty directory, and an empty PostgreSQL database in server mode): validates
member paths and the manifest, verifies every checksum, checks SQLite integrity, upgrades the
schema if the backup is older, checks that every referenced blob exists, stores the blobs
(uploading them when an object store is configured), then writes metadata. A new service token is
generated on first start.

Encryption (ADR-020, :mod:`axiom_api.backup_crypto`): with ``AXIOM_BACKUP_RECIPIENT`` set,
the finished, signed archive is encrypted for that X25519 public key before it is published;
``AXIOM_BACKUP_ENCRYPTION=required`` refuses to write an unencrypted backup. Verify and
restore decrypt with the private key (``--identity``); plaintext archives still work.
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
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from sqlalchemy import Connection, Engine, Table, create_engine, inspect, select, update

from axiom_api import __version__, backup_crypto, signing
from axiom_api.objectstore import remote_for
from axiom_api.persistence.db import WRITE_LOCK_KEY, engine_for, make_engine, migration_engine_for
from axiom_api.persistence.migrate import current_revision, grant_roles, head_revision, upgrade
from axiom_api.persistence.models import Base
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError
from axiom_engine.storage.local import LocalArtifactStore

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
_BATCH = 1000


@dataclass(frozen=True)
class BackupReport:
    path: Path
    schema_revision: str | None
    files: int
    bytes: int
    counts: dict[str, int]
    encrypted_for: str | None = None  # recipient key id when the archive is encrypted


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


def _snapshot_sqlite(db_path: Path, snapshot: Path) -> None:
    src = sqlite3.connect(db_path, timeout=30)
    dst = sqlite3.connect(snapshot)
    try:
        src.backup(dst)  # consistent point-in-time copy, safe under concurrent writers
    finally:
        dst.close()
        src.close()


def _plain_sqlite(path: Path) -> Engine:
    """A SQLite engine for an archive's metadata file (no WAL: one self-contained file)."""
    return create_engine(f"sqlite:///{path.as_posix()}")


def copy_metadata(src: Connection, dst: Connection) -> dict[str, int]:
    """Copy every table of the current schema, parents before children.

    References to rows that may not be copied yet (a run retrying another run, a dataset's
    latest version, ...) are inserted empty and filled in once every table is copied, so
    foreign keys hold at every step.
    """
    tables = Base.metadata.sorted_tables
    position = {t.name: i for i, t in enumerate(tables)}
    copied: dict[str, int] = {}
    pending: list[tuple[Table, list[str], list[dict[str, Any]]]] = []
    for i, table in enumerate(tables):
        later = sorted(
            {fk.parent.name for fk in table.foreign_keys if position[fk.column.table.name] >= i}
        )
        pk = [c.name for c in table.primary_key.columns]
        links: list[dict[str, Any]] = []
        n = 0
        result = src.execution_options(yield_per=_BATCH).execute(select(table))
        for part in result.partitions():
            rows = [dict(r._mapping) for r in part]
            for row in rows:
                if any(row.get(c) is not None for c in later):
                    links.append({**{k: row[k] for k in pk}, **{c: row[c] for c in later}})
                    for c in later:
                        row[c] = None
            dst.execute(table.insert(), rows)
            n += len(rows)
        if links:
            pending.append((table, pk, links))
        copied[table.name] = n
    for table, pk, links in pending:
        for link in links:
            values = {c: v for c, v in link.items() if c not in pk}
            dst.execute(update(table).where(*[table.c[k] == link[k] for k in pk]).values(values))
    return copied


def _export_postgres(engine: Engine, snapshot: Path) -> None:
    """Copy PostgreSQL metadata into a SQLite file, from one consistent snapshot."""
    head = head_revision()
    out = _plain_sqlite(snapshot)
    try:
        upgrade(out)
        with (
            engine.connect().execution_options(isolation_level="REPEATABLE READ") as src,
            out.begin() as dst,
            src.begin(),
        ):
            src.exec_driver_sql("SET TRANSACTION READ ONLY")
            src.exec_driver_sql("SET LOCAL statement_timeout = 0")  # large tables take time
            found = src.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            if found != head:
                raise EngineError(
                    "backup_schema_mismatch",
                    "The database schema is not at this version's revision; run axiom-migrate.",
                )
            copy_metadata(src, dst)
    finally:
        out.dispose()


def create_backup(settings: Settings, out: Path) -> BackupReport:
    """Back up metadata and every referenced blob into one verified archive.

    Works the same for a local workspace (SQLite + blobs on disk) and a server deployment
    (PostgreSQL + object storage); the archive format is identical, so a backup of either
    can be restored into either.
    """
    home = settings.home
    postgres = bool(settings.database_url)
    recipient = _recipient(settings)
    if not postgres and not (home / DB_NAME).exists():
        raise EngineError("no_workspace", "No Axiom metadata database found in the workspace.")
    store = LocalArtifactStore(home, remote_for(settings))
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        snapshot = Path(tmp) / DB_NAME
        if postgres:
            engine = engine_for(settings, "admin")
            try:
                _export_postgres(engine, snapshot)
            finally:
                engine.dispose()
        else:
            _snapshot_sqlite(home / DB_NAME, snapshot)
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
                if not m:
                    raise EngineError("backup_blob_missing", f"Invalid artifact locator: {loc}")
                try:
                    blob = store.resolve(loc)  # server mode: downloaded and checked
                except EngineError as exc:
                    if exc.code == "artifact_corrupt":
                        raise EngineError(
                            "backup_blob_corrupt", f"Artifact content failed checksum: {loc}"
                        ) from exc
                    raise EngineError(
                        "backup_blob_missing", f"Referenced artifact content is missing: {loc}"
                    ) from exc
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
                "source": "postgresql" if postgres else "sqlite",
                "schema_revision": revision[0] if revision else None,
                "counts": _counts(snapshot),
                "files": files,
                "excluded": [
                    "secrets/service_token",
                    "secrets/model_signing_key",
                    "secrets/artifact_signing_key",
                    "secrets/connector_key",
                    "staging/",
                    "logs/",
                ],
            }
            manifest_bytes = json.dumps(manifest, indent=2).encode()
            zf.writestr("manifest.json", manifest_bytes)
            envelope = signing.load_signer(settings).sign(
                {
                    "subject": "backup",
                    "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
                }
            )
            zf.writestr(signing.BACKUP_MEMBER, json.dumps(envelope, indent=2, sort_keys=True))
        encrypted_for = None
        if recipient is not None:
            sealed = Path(tmp) / "backup.enc"
            encrypted_for = backup_crypto.encrypt_file(partial, sealed, recipient)["recipient"]
            partial.unlink()  # no plaintext copy is left next to the published archive
            partial = sealed
        partial.replace(out)  # atomic publish of the finished archive
    total = sum(int(f["size"]) for f in files)
    return BackupReport(
        out, manifest["schema_revision"], len(files), total, manifest["counts"], encrypted_for
    )


def _recipient(settings: Settings) -> X25519PublicKey | None:
    """Fail closed before any work: required encryption without a recipient is an error."""
    mode = settings.backup_encryption
    if mode == "off":
        return None
    if not settings.backup_recipient:
        if mode == "required":
            raise EngineError(
                "backup_encryption_required",
                "AXIOM_BACKUP_ENCRYPTION=required, but AXIOM_BACKUP_RECIPIENT is not set.",
            )
        return None
    return backup_crypto.load_recipient(settings.backup_recipient)


@contextmanager
def plaintext_archive(
    archive: Path, identity: X25519PrivateKey | None, workdir: Path
) -> Iterator[Path]:
    """The archive itself, or a decrypted copy in ``workdir`` removed afterwards."""
    if not backup_crypto.is_encrypted(archive):
        yield archive
        return
    if identity is None:
        header = backup_crypto.read_header(archive)
        raise EngineError(
            "backup_key_required",
            "This backup is encrypted; give the private key with --identity "
            f"(recipient {str(header.get('recipient'))[:16]}).",
        )
    tmp = Path(tempfile.mkdtemp(dir=workdir, prefix=".axiom-decrypt-"))
    try:
        plain = tmp / "backup.zip"
        backup_crypto.decrypt_file(archive, plain, identity)
        yield plain
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _read_manifest(zf: zipfile.ZipFile) -> dict[str, Any]:
    try:
        manifest: dict[str, Any] = json.loads(zf.read("manifest.json"))
    except (KeyError, json.JSONDecodeError) as exc:
        raise EngineError("backup_invalid", "The archive has no valid manifest.") from exc
    if manifest.get("format") != FORMAT or manifest.get("format_version") != FORMAT_VERSION:
        raise EngineError("backup_invalid", "Unsupported backup format.")
    return manifest


def _check_signature(zf: zipfile.ZipFile, trusted: dict[str, bytes] | None) -> dict[str, Any]:
    """An unsigned (pre-P8.5) archive is reported as such; a signature that is present must
    be valid and cover this manifest. Whether its key is trusted is reported, not enforced
    here: a restore on a new machine may not hold the original key."""
    if signing.BACKUP_MEMBER not in zf.namelist():
        return {"signed": False, "verified": False, "reason": "not signed"}
    try:
        envelope = json.loads(zf.read(signing.BACKUP_MEMBER))
    except json.JSONDecodeError as exc:
        raise EngineError(
            "backup_signature_invalid", "The backup signature is unreadable."
        ) from exc
    verdict = signing.verify_envelope(envelope, trusted or {})
    digest = hashlib.sha256(zf.read("manifest.json")).hexdigest()
    st = verdict.statement or {}
    if not verdict.valid or st.get("subject") != "backup" or st.get("manifest_sha256") != digest:
        raise EngineError(
            "backup_signature_invalid", "The backup signature does not match its manifest."
        )
    return {"signed": True, **verdict.as_dict(), "content_matches": True}


def verify_backup(
    archive: Path,
    trusted: dict[str, bytes] | None = None,
    identity: X25519PrivateKey | None = None,
) -> dict[str, Any]:
    """Validate member names, the signature (if any) and every checksum without extracting.

    The returned manifest carries a ``signature`` entry (signed, verified, key_trusted, ...)
    and ``encrypted_for`` (the recipient key id, or None). An encrypted archive is decrypted
    into a temporary file next to it (``identity`` required) and checked in full.
    """
    encrypted_for = None
    if backup_crypto.is_encrypted(archive):
        encrypted_for = backup_crypto.read_header(archive).get("recipient")
    with plaintext_archive(archive, identity, archive.parent) as plain:
        manifest = _verify_plain(plain, trusted)
    manifest["encrypted_for"] = encrypted_for
    return manifest


def _verify_plain(archive: Path, trusted: dict[str, bytes] | None) -> dict[str, Any]:
    with zipfile.ZipFile(archive) as zf:
        manifest = _read_manifest(zf)
        manifest["signature"] = _check_signature(zf, trusted)
        expected = {f["path"]: f for f in manifest["files"]}
        names = set(zf.namelist()) - {"manifest.json", signing.BACKUP_MEMBER}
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


def restore_backup(
    archive: Path, settings: Settings, identity: X25519PrivateKey | None = None
) -> dict[str, Any]:
    """Restore into an empty workspace directory (and, in server mode, an empty database).

    Order: verify the archive, check the metadata file, store every blob (uploaded to the
    object store when one is configured), and only then write metadata, so restored metadata
    never points at missing content.
    """
    home = settings.home
    if home.exists() and any(home.iterdir()):
        raise EngineError("restore_target_not_empty", "Restore only into an empty directory.")
    postgres = bool(settings.database_url)
    # Restore creates the schema: the owner role (AXIOM_DATABASE_MIGRATION_URL) when set.
    engine = migration_engine_for(settings) if postgres else None
    try:
        if engine is not None and inspect(engine).get_table_names():
            raise EngineError(
                "restore_target_not_empty", "Restore only into an empty metadata database."
            )
        if backup_crypto.is_encrypted(archive) and identity is None:
            with plaintext_archive(archive, None, home):  # raises backup_key_required
                pass
        home.mkdir(parents=True, exist_ok=True)
        with plaintext_archive(archive, identity, home) as plain:
            manifest, engine = _restore_plain(plain, settings, home, engine)
        revision = current_revision(engine)
        if postgres:
            grant_roles(engine, settings)  # ADR-023: the app and worker roles' privileges
    finally:
        if engine is not None:
            engine.dispose()
    return {**manifest, "restored_schema_revision": revision}


def _restore_plain(
    archive: Path, settings: Settings, home: Path, engine: Engine | None
) -> tuple[dict[str, Any], Engine]:
    """The restore steps on a plaintext archive; returns the manifest and the metadata engine."""
    manifest = _verify_plain(archive, signing.trusted_keys(settings))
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
        if engine is None:
            for item in staging.iterdir():
                item.replace(home / item.name)
            engine = make_engine(home / DB_NAME)
            upgrade(engine)  # bring an older backup up to the current schema
        else:
            store = LocalArtifactStore(home, remote_for(settings))
            for meta in manifest["files"]:
                if meta["path"] != DB_NAME:
                    store.commit_file(staging / meta["path"])
            snapshot = _plain_sqlite(staging / DB_NAME)
            try:
                upgrade(snapshot)  # older backups first reach the current schema
                upgrade(engine)
                with snapshot.connect() as src, engine.begin() as dst:
                    dst.exec_driver_sql(f"SELECT pg_advisory_xact_lock({WRITE_LOCK_KEY})")
                    dst.exec_driver_sql("SET LOCAL statement_timeout = 0")
                    copy_metadata(src, dst)
            finally:
                snapshot.dispose()
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return manifest, engine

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
``AXIOM_BACKUP_ENCRYPTION=required`` (and, since ADR-028, ``auto`` in server mode) refuses to
write an unencrypted backup. Verify and restore decrypt with the private key (``--identity``);
plaintext archives still work.

ADR-028 (disaster recovery):
* plaintext (the snapshot, the zip before encryption, decrypted copies for verify) exists only
  in a private 0700 directory under ``AXIOM_BACKUP_WORK_DIR``, never next to the archive, and
  is removed afterwards (leftovers of killed runs are swept on the next run);
* archives are published without ever replacing a file (``backup_exists``) and made read-only;
* ``<archive>.sig.json`` signs the archive file as written (sha256, size, name, manifest
  sha256). It can be checked without the decryption key, before anything is decrypted, and
  it is bound to the inner manifest signature;
* the manifest carries a ``recovery`` section: key ids the restore needs, pools, object count,
  and how the snapshot was made consistent;
* restore requires a signature by a trusted key (``allow_unsigned`` for archives made before
  P8.5), refuses duplicate, linked, encrypted or unusual zip members, checks free space, and
  runs :func:`axiom_api.recovery.check_deployment` on the result, which it records in the
  restored deployment's audit log.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator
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
# ADR-028: the detached signature over the archive file, and generated archive names.
ARCHIVE_SIG_SUFFIX = ".sig.json"
ARCHIVE_SUBJECT = "backup-archive"
ARCHIVE_NAME_RE = re.compile(r"^axiom-backup-(\d{8}T\d{6}Z)\.zip(\.enc)?$")
WORK_PREFIX = ".axiom-backup-"
DECRYPT_PREFIX = ".axiom-decrypt-"
_STALE_AFTER_S = 3600  # leftovers of a killed run, older than this and not of a live process
_MAX_SIG_BYTES = 64 * 1024
_OWNER_FILE = "owner.pid"


@dataclass(frozen=True)
class BackupReport:
    path: Path
    schema_revision: str | None
    files: int
    bytes: int
    counts: dict[str, int]
    encrypted_for: str | None = None  # recipient key id when the archive is encrypted
    archive_sha256: str = ""
    archive_bytes: int = 0
    signature_path: Path | None = None
    created_at: str = ""
    recovery: dict[str, Any] | None = None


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


# --- ADR-028: private staging, no-clobber publishing, archive signatures ------------------------
def archive_name(created: dt.datetime, encrypted: bool) -> str:
    """``axiom-backup-<UTC>.zip[.enc]``: the names retention and off-site copies work with."""
    return f"axiom-backup-{created.strftime('%Y%m%dT%H%M%SZ')}.zip" + (".enc" if encrypted else "")


def signature_path(archive: Path) -> Path:
    return archive.with_name(archive.name + ARCHIVE_SIG_SUFFIX)


def work_root(settings: Settings) -> Path:
    """Where plaintext staging goes: ``AXIOM_BACKUP_WORK_DIR`` or the system temp directory."""
    root = (
        Path(settings.backup_work_dir) if settings.backup_work_dir else Path(tempfile.gettempdir())
    )
    if not root.is_dir():
        raise EngineError(
            "backup_work_dir_missing", "AXIOM_BACKUP_WORK_DIR does not name an existing directory."
        )
    return root


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        return True  # no cheap check: leftovers are removed by age alone (below)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _sweep_stale(root: Path, prefix: str) -> None:
    """Remove private directories left by killed runs: older than an hour, owned by this user,
    and not belonging to a process that is still alive (POSIX) or older than a day (Windows)."""
    now = time.time()
    getuid = getattr(os, "getuid", None)
    for entry in root.glob(prefix + "*"):
        try:
            st = entry.lstat()
            if not stat.S_ISDIR(st.st_mode) or now - st.st_mtime < _STALE_AFTER_S:
                continue
            if getuid is not None and st.st_uid != getuid():
                continue
            try:
                pid = int((entry / _OWNER_FILE).read_text(encoding="ascii"))
            except (OSError, ValueError):
                pid = 0
            if os.name == "nt" and now - st.st_mtime < 24 * _STALE_AFTER_S:
                continue
            if os.name != "nt" and pid and pid != os.getpid() and _pid_alive(pid):
                continue
            _rmtree(entry)
        except OSError:
            continue


def _rmtree(path: Path) -> None:
    def retry(func: Callable[..., Any], failed: str, _exc: object) -> None:
        os.chmod(failed, stat.S_IWRITE | stat.S_IREAD)  # read-only files on Windows
        func(failed)

    shutil.rmtree(path, onerror=retry)


@contextmanager
def private_dir(root: Path, prefix: str) -> Iterator[Path]:
    """A new directory only this user can enter (``mkdtemp``: 0700), removed afterwards."""
    _sweep_stale(root, prefix)
    path = Path(tempfile.mkdtemp(dir=root, prefix=prefix))
    try:
        (path / _OWNER_FILE).write_text(str(os.getpid()), encoding="ascii")
        yield path
    finally:
        try:
            _rmtree(path)
        except OSError:
            shutil.rmtree(path, ignore_errors=True)


def _sha256_size(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def publish(dest: Path, write: Callable[[Path], object]) -> tuple[str, int]:
    """Create ``dest`` from ``write(tmp)`` whole or not at all, never replacing a file.

    ``tmp`` is a new name in ``dest``'s directory; the finished file is flushed to disk, then
    hard-linked (POSIX) or renamed (Windows) into place, both of which fail if ``dest`` exists.
    Returns the sha256 and size of what was published; the file is left read-only.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() or dest.is_symlink():
        raise EngineError("backup_exists", f"{dest.name} already exists; backups never overwrite.")
    tmp = dest.with_name(f".{dest.name}.{secrets.token_hex(6)}.partial")
    try:
        write(tmp)
        with tmp.open("rb+") as fh:
            os.fsync(fh.fileno())
        digest, size = _sha256_size(tmp)
        try:
            if os.name == "nt":
                os.rename(tmp, dest)
            else:
                os.link(tmp, dest)
        except FileExistsError as exc:
            raise EngineError(
                "backup_exists", f"{dest.name} already exists; backups never overwrite."
            ) from exc
    finally:
        tmp.unlink(missing_ok=True)
    dest.chmod(stat.S_IRUSR | stat.S_IRGRP)
    return digest, size


def _copy_to(src: Path) -> Callable[[Path], None]:
    def write(dst: Path) -> None:
        with src.open("rb") as fi, dst.open("xb") as fo:
            shutil.copyfileobj(fi, fo, _CHUNK)

    return write


def _bytes_to(data: bytes) -> Callable[[Path], None]:
    def write(dst: Path) -> None:
        with dst.open("xb") as fo:
            fo.write(data)

    return write


def _grouped(con: sqlite3.Connection, sql: str) -> dict[str, int]:
    try:
        return {str(k): int(n) for k, n in con.execute(sql)}
    except sqlite3.OperationalError:
        return {}


def _recovery_info(
    snapshot: Path, settings: Settings, signer_key_id: str, files: list[dict[str, Any]]
) -> dict[str, Any]:
    """What a restore needs besides the archive, recorded (ids only, never key material)."""
    con = sqlite3.connect(snapshot)
    try:
        connector = _grouped(con, "SELECT key_id, count(*) FROM connector_secrets GROUP BY key_id")
        signatures = _grouped(
            con, "SELECT key_id, count(*) FROM artifact_signatures GROUP BY key_id"
        )
        pools = sorted(_grouped(con, "SELECT worker_pool, count(*) FROM projects GROUP BY 1"))
        models = _grouped(con, "SELECT 'n', count(*) FROM model_versions").get("n", 0)
    finally:
        con.close()
    blobs = [f for f in files if f["path"] != DB_NAME]
    needs = [
        "the backup identity (X25519 private key) if the archive is encrypted",
        f"trust in signing key {signer_key_id} (AXIOM_SIGNING_KEY, or --public-key)",
    ]
    if connector:
        needs.append(
            "AXIOM_SECRETS_KEY (or AXIOM_SECRETS_PREVIOUS_KEYS) with key id(s) "
            + ", ".join(sorted(connector))
            + " to use the stored connector secrets"
        )
    if models:
        needs.append("the model signing key (secrets/model_signing_key) to load model bundles")
    return {
        "backup_signing_key_id": signer_key_id,
        "connector_secret_key_ids": connector,
        "artifact_signature_key_ids": signatures,
        "worker_pools": pools,
        "deployment": {
            "mode": "server" if settings.server_mode else "local",
            "database": "postgresql" if settings.database_url else "sqlite",
            "object_store": settings.object_store,
        },
        "objects": {"count": len(blobs), "bytes": sum(int(f["size"]) for f in blobs)},
        "consistency": (
            "metadata from one REPEATABLE READ snapshot"
            if settings.database_url
            else "metadata from SQLite's online backup"
        )
        + "; every object referenced by that snapshot is included and verified by sha256",
        "restore_needs": needs,
    }


def create_backup(settings: Settings, out: Path) -> BackupReport:
    """Back up metadata and every referenced blob into one verified archive.

    Works the same for a local workspace (SQLite + blobs on disk) and a server deployment
    (PostgreSQL + object storage); the archive format is identical, so a backup of either
    can be restored into either. ``out`` may be a directory: the archive is then named
    ``axiom-backup-<UTC time>.zip[.enc]`` inside it.
    """
    home = settings.home
    postgres = bool(settings.database_url)
    recipient = _recipient(settings)
    if not postgres and not (home / DB_NAME).exists():
        raise EngineError("no_workspace", "No Axiom metadata database found in the workspace.")
    created = dt.datetime.now(dt.UTC).replace(microsecond=0)
    if out.is_dir():
        out = out / archive_name(created, recipient is not None)
    sig_out = signature_path(out)
    for path in (out, sig_out):
        if path.exists() or path.is_symlink():
            raise EngineError(
                "backup_exists", f"{path.name} already exists; backups never overwrite."
            )
    signer = signing.load_signer(settings)  # fail before any work
    store = LocalArtifactStore(home, remote_for(settings))
    out.parent.mkdir(parents=True, exist_ok=True)
    with private_dir(work_root(settings), WORK_PREFIX) as tmp:
        snapshot = tmp / DB_NAME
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
        partial = tmp / "backup.zip"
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
                "created_at": created.isoformat(),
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
                "recovery": _recovery_info(snapshot, settings, signer.key_id, files),
            }
            manifest_bytes = json.dumps(manifest, indent=2).encode()
            manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
            zf.writestr("manifest.json", manifest_bytes)
            envelope = signer.sign({"subject": "backup", "manifest_sha256": manifest_sha})
            zf.writestr(signing.BACKUP_MEMBER, json.dumps(envelope, indent=2, sort_keys=True))
        encrypted_for = None
        if recipient is not None:
            sealed: dict[str, Any] = {}
            zipped, key = partial, recipient

            def write(dst: Path) -> None:
                sealed.update(backup_crypto.encrypt_file(zipped, dst, key))

            archive_sha, archive_bytes = publish(out, write)
            encrypted_for = str(sealed["recipient"])
        else:
            archive_sha, archive_bytes = publish(out, _copy_to(partial))
    statement = {
        "subject": ARCHIVE_SUBJECT,
        "archive_name": out.name,
        "archive_sha256": archive_sha,
        "archive_size": archive_bytes,
        "manifest_sha256": manifest_sha,
        "encrypted_for": encrypted_for,
        "created_at": manifest["created_at"],
        "schema_revision": manifest["schema_revision"],
    }
    sidecar = json.dumps(signer.sign(statement), indent=2, sort_keys=True).encode()
    publish(sig_out, _bytes_to(sidecar))
    total = sum(int(f["size"]) for f in files)
    return BackupReport(
        out,
        manifest["schema_revision"],
        len(files),
        total,
        manifest["counts"],
        encrypted_for,
        archive_sha,
        archive_bytes,
        sig_out,
        manifest["created_at"],
        manifest["recovery"],
    )


def _recipient(settings: Settings) -> X25519PublicKey | None:
    """Fail closed before any work: required encryption without a recipient is an error.
    ADR-028: in server mode ``auto`` means required; only an explicit ``off`` allows
    unencrypted backups there."""
    mode = settings.backup_encryption
    if mode == "off":
        return None
    if not settings.backup_recipient:
        if mode == "required" or settings.server_mode:
            raise EngineError(
                "backup_encryption_required",
                "Backups must be encrypted (AXIOM_BACKUP_ENCRYPTION=required, or server mode): "
                "set AXIOM_BACKUP_RECIPIENT to the public key from axiom-admin backup-keygen.",
            )
        return None
    return backup_crypto.load_recipient(settings.backup_recipient)


@contextmanager
def plaintext_archive(
    archive: Path, identity: X25519PrivateKey | None, workdir: Path
) -> Iterator[Path]:
    """The archive itself, or a decrypted copy in a private directory under ``workdir``,
    removed afterwards (also when verification fails)."""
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
    with private_dir(workdir, DECRYPT_PREFIX) as tmp:
        plain = tmp / "backup.zip"
        backup_crypto.decrypt_file(archive, plain, identity)
        yield plain


def check_archive_signature(archive: Path, trusted: dict[str, bytes]) -> dict[str, Any]:
    """ADR-028: check ``<archive>.sig.json`` against the archive file as stored, without
    decrypting anything. Absent: reported (archives from before ADR-028). Present: it must be
    valid and match the file exactly, or the archive is refused."""
    sig = signature_path(archive)
    if not sig.is_file():
        return {
            "present": False,
            "verified": False,
            "reason": "no archive signature (made before ADR-028, or copied without its "
            f"{ARCHIVE_SIG_SUFFIX} file)",
        }
    try:
        if sig.stat().st_size > _MAX_SIG_BYTES:
            raise ValueError("too large")
        envelope = json.loads(sig.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EngineError(
            "backup_signature_invalid", "The archive signature file is unreadable."
        ) from exc
    verdict = signing.verify_envelope(envelope, trusted)
    st = verdict.statement or {}
    if not verdict.valid or st.get("subject") != ARCHIVE_SUBJECT:
        raise EngineError("backup_signature_invalid", "The archive signature is not valid.")
    digest, size = _sha256_size(archive)
    if digest != st.get("archive_sha256") or size != st.get("archive_size"):
        raise EngineError(
            "backup_corrupt", "The archive does not match its signature: it was changed or damaged."
        )
    return {
        "present": True,
        **verdict.as_dict(),
        "archive_sha256": digest,
        "archive_name": st.get("archive_name"),
        "name_matches": st.get("archive_name") == archive.name,
        "created_at": st.get("created_at"),
        "manifest_sha256": st.get("manifest_sha256"),
        "encrypted_for": st.get("encrypted_for"),
    }


def _bind(manifest: dict[str, Any], outer: dict[str, Any]) -> None:
    """The archive signature must describe the manifest inside (no swapped contents)."""
    if outer.get("present") and outer.get("manifest_sha256") != manifest.get("manifest_sha256"):
        raise EngineError(
            "backup_signature_invalid", "The archive signature belongs to a different backup."
        )


def signature_verdict(result: dict[str, Any]) -> tuple[bool, str]:
    """Is this backup signed by a trusted key? Every signature present must be trusted; with
    the contents checked, the manifest signature is required; without (no identity), the
    archive signature is."""
    outer = result.get("archive_signature") or {}
    inner = result.get("signature") or {}
    if outer.get("present") and not outer.get("verified"):
        return False, f"archive signature: {outer.get('reason') or 'not trusted'}"
    if result.get("contents_checked"):
        if not inner.get("verified"):
            return False, f"manifest signature: {inner.get('reason') or 'not trusted'}"
        return True, "signed by a trusted key"
    if outer.get("verified"):
        return True, "archive signature verified; contents not checked (no identity given)"
    return False, str(outer.get("reason") or "not signed")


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
    be valid and cover this manifest. Whether its key is trusted is reported here and
    enforced by the caller (restore requires it unless told otherwise)."""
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
    *,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Check the archive signature, then (when readable) every member and checksum.

    The result carries ``archive_signature`` (the ``.sig.json`` check), ``signature`` (the
    manifest signature), ``contents_checked`` and ``encrypted_for``. An encrypted archive
    without ``identity`` is checked only against its archive signature (which must exist);
    with it, it is decrypted into a private directory under ``work_dir`` and checked in full.
    """
    trusted = trusted or {}
    outer = check_archive_signature(archive, trusted)
    encrypted_for = None
    if backup_crypto.is_encrypted(archive):
        encrypted_for = backup_crypto.read_header(archive).get("recipient")
        if identity is None and outer["present"]:
            return {
                "contents_checked": False,
                "archive_signature": outer,
                "signature": None,
                "encrypted_for": encrypted_for,
                "schema_revision": None,
                "counts": {},
                "files": [],
            }
    with plaintext_archive(archive, identity, work_dir or Path(tempfile.gettempdir())) as plain:
        manifest = _verify_plain(plain, trusted)
    _bind(manifest, outer)
    manifest.update(contents_checked=True, archive_signature=outer, encrypted_for=encrypted_for)
    return manifest


_REGULAR_MODES = (0, stat.S_IFREG)


def _check_members(zf: zipfile.ZipFile) -> None:
    """Refuse anything but plain files with expected names: no duplicates (which would let
    the checked and the extracted member differ), links, directories, devices, encrypted
    members or unusual compression."""
    infos = zf.infolist()
    names = [i.filename for i in infos]
    if len(names) != len(set(names)):
        raise EngineError("backup_unsafe", "The archive has duplicate member names.")
    for info in infos:
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (
            info.is_dir()
            or kind not in _REGULAR_MODES
            or info.flag_bits & 0x1
            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        ):
            raise EngineError("backup_unsafe", f"Unsupported archive member: {info.filename[:80]}")


def _verify_plain(archive: Path, trusted: dict[str, bytes] | None) -> dict[str, Any]:
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise EngineError("backup_invalid", "Not a readable backup archive.") from exc
    with zf:
        _check_members(zf)
        manifest = _read_manifest(zf)
        manifest["signature"] = _check_signature(zf, trusted)
        manifest["manifest_sha256"] = hashlib.sha256(zf.read("manifest.json")).hexdigest()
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
                    if size > int(meta["size"]):
                        raise EngineError("backup_corrupt", f"{name} is larger than recorded.")
            if h.hexdigest() != meta["sha256"] or size != meta["size"]:
                raise EngineError("backup_corrupt", f"Checksum mismatch for {name}.")
            m = BLOB_RE.match(name)
            if m and m.group(1) + m.group(2) != meta["sha256"]:
                raise EngineError(
                    "backup_corrupt", f"Blob name does not match its content: {name}."
                )
    return manifest


def _check_space(where: Path, needed: int, what: str) -> None:
    free = shutil.disk_usage(where).free
    if free < needed:
        raise EngineError(
            "restore_no_space",
            f"Not enough free space for {what}: {needed} bytes needed, {free} free.",
        )


def _require_trust(manifest: dict[str, Any], allow_unsigned: bool) -> None:
    ok, reason = signature_verdict(manifest)
    if not ok and not allow_unsigned:
        raise EngineError(
            "backup_signature_required",
            f"Restore needs a backup signed by a trusted key ({reason}). Set AXIOM_SIGNING_KEY "
            "to the deployment's key or pass --public-key; --allow-unsigned accepts backups "
            "made before signatures (P8.5) or signed by a key you cannot check.",
        )


def restore_backup(
    archive: Path,
    settings: Settings,
    identity: X25519PrivateKey | None = None,
    *,
    public_keys: list[str] | None = None,
    allow_unsigned: bool = False,
    objects: str = "full",
) -> dict[str, Any]:
    """Restore into an empty workspace directory (and, in server mode, an empty database).

    Order: check the archive signature (before decrypting), decrypt, verify every member and
    checksum and the manifest signature (which must be trusted unless ``allow_unsigned``),
    check the metadata file, store every blob (uploaded to the object store when one is
    configured), and only then write metadata, so restored metadata never points at missing
    content. Afterwards the restored deployment is checked (:mod:`axiom_api.recovery`) and
    the restore is recorded in its audit log.
    """
    from axiom_api import recovery  # noqa: PLC0415 - recovery imports this module

    home = settings.home
    if home.exists() and any(home.iterdir()):
        raise EngineError("restore_target_not_empty", "Restore only into an empty directory.")
    postgres = bool(settings.database_url)
    trusted = signing.trusted_keys(settings, public_keys)
    outer = check_archive_signature(archive, trusted)  # nothing is decrypted before this
    if outer["present"] and not outer["verified"] and not allow_unsigned:
        _require_trust({"archive_signature": outer}, allow_unsigned)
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
        _check_space(home, archive.stat().st_size, "the decrypted archive")
        with plaintext_archive(archive, identity, home) as plain:
            manifest, engine = _restore_plain(
                plain,
                settings,
                engine,
                trusted=trusted,
                outer=outer,
                allow_unsigned=allow_unsigned,
            )
        revision = current_revision(engine)
        if postgres:
            grant_roles(engine, settings)  # ADR-023: the app and worker roles' privileges
    finally:
        if engine is not None:
            engine.dispose()
    verification = recovery.check_deployment(
        settings, expected_counts=manifest.get("counts"), objects=objects
    )
    ok, reason = signature_verdict({**manifest, "contents_checked": True})
    audited = recovery.audit(
        settings,
        "admin restore",
        verification["ok"],
        {
            "archive_sha256": outer.get("archive_sha256") or _sha256(archive),
            "backup_created_at": manifest.get("created_at"),
            "signed_by": (manifest.get("signature") or {}).get("key_id"),
            "signature_trusted": ok,
            "verified": verification["ok"],
        },
    )
    return {
        **manifest,
        "restored_schema_revision": revision,
        "archive_signature": outer,
        "signature_trusted": ok,
        "signature_reason": reason,
        "verification": verification,
        "audited": audited,
    }


def _restore_plain(
    archive: Path,
    settings: Settings,
    engine: Engine | None,
    *,
    trusted: dict[str, bytes],
    outer: dict[str, Any],
    allow_unsigned: bool,
) -> tuple[dict[str, Any], Engine]:
    """The restore steps on a plaintext archive; returns the manifest and the metadata engine."""
    home = settings.home
    manifest = _verify_plain(archive, trusted)
    _bind(manifest, outer)
    manifest["archive_signature"] = outer
    _require_trust({**manifest, "contents_checked": True}, allow_unsigned)
    _check_space(home, sum(int(f["size"]) for f in manifest["files"]), "the restored files")
    staging = Path(tempfile.mkdtemp(dir=home, prefix=".restore-"))
    root = staging.resolve()
    try:
        with zipfile.ZipFile(archive) as zf:
            for meta in manifest["files"]:
                target = staging / meta["path"]
                if not target.resolve().is_relative_to(root):
                    raise EngineError("backup_unsafe", "An archive member escapes the target.")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(meta["path"]) as src, target.open("xb") as dst:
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

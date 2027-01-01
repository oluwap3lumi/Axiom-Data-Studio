"""ADR-028 gate: encrypted, doubly signed backups; tampered, unsigned or untrusted archives are
refused before anything is decrypted or written; plaintext never sits next to an archive;
archives are never overwritten; restores are checked (counts, objects, foreign keys, audit
chain) and audited; off-site copies are encrypted, locked and checksum-verified; a restore
into a clean environment from the off-site copy completes and verifies."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from sqlalchemy import select

from axiom_api import backup, backup_crypto, signing
from axiom_api.admin import main as admin
from axiom_api.backup import (
    WORK_PREFIX,
    check_archive_signature,
    create_backup,
    restore_backup,
    signature_path,
    verify_backup,
)
from axiom_api.backup_offsite import Offsite
from axiom_api.main import create_app
from axiom_api.persistence.db import engine_for, make_session_factory, session_scope
from axiom_api.persistence.models import AuditEvent, OpsRun
from axiom_api.recovery import check_deployment
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.worker import Runner
from tests import server_storage
from tests.conftest import TOKEN
from tests.integration.test_backup_restore import _populate, _snapshot, _target, trust


def _keys(tmp_path: Path) -> tuple[str, Any, Path]:
    id_file = tmp_path / "keys" / "backup-identity.key"
    id_file.parent.mkdir()
    public = backup_crypto.generate_identity(id_file)
    return public, backup_crypto.load_identity(id_file), id_file


def _encrypted(settings: Settings, public: str, work: Path) -> Settings:
    work.mkdir(exist_ok=True)
    return replace(
        settings,
        backup_recipient=public,
        backup_encryption="required",
        backup_work_dir=str(work),
    )


def _events(settings: Settings, action: str) -> list[AuditEvent]:
    engine = engine_for(settings, "admin")
    try:
        with session_scope(make_session_factory(engine), write=False) as s:
            rows = list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))
            s.expunge_all()
            return rows
    finally:
        engine.dispose()


def _rewrite(src: Path, dst: Path, change: Any) -> None:
    """Copy a zip, letting ``change(name, data)`` return new data, or None to drop it."""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for info in zin.infolist():
            data = change(info.filename, zin.read(info.filename))
            if data is not None:
                zout.writestr(info, data)


# -- acceptance: a stolen archive reveals nothing; tampering is refused ------------------------
def test_stolen_archive_is_ciphertext_and_tampering_is_refused_before_decryption(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    _populate(client, runner)
    public, identity, _ = _keys(tmp_path)
    enc = _encrypted(settings, public, tmp_path / "work")
    out = tmp_path / "backups"
    out.mkdir()
    report = create_backup(enc, out)
    archive = report.path
    assert backup.ARCHIVE_NAME_RE.match(archive.name) and archive.name.endswith(".zip.enc")
    raw = archive.read_bytes()
    assert not zipfile.is_zipfile(archive)
    for marker in (b"metadata.sqlite", b"SQLite format 3", b"orders", b"manifest.json"):
        assert marker not in raw  # no readable names, metadata or data without the key
    assert sorted(p.name for p in out.iterdir()) == [archive.name, archive.name + ".sig.json"]
    if os.name == "posix":
        assert stat.S_IMODE(archive.stat().st_mode) == 0o440
    assert not list((tmp_path / "work").iterdir())  # plaintext staging removed

    trusted = signing.trusted_keys(settings)
    assert check_archive_signature(archive, trusted)["verified"] is True

    # One flipped byte: refused by the archive signature, without the key.
    tampered = out / "tampered"
    tampered.mkdir()
    bad = tampered / archive.name
    flipped = bytearray(raw)
    flipped[len(flipped) // 2] ^= 0x01
    bad.write_bytes(bytes(flipped))
    signature_path(bad).write_bytes(signature_path(archive).read_bytes())
    with pytest.raises(EngineError) as err:
        verify_backup(bad, trusted)
    assert err.value.code == "backup_corrupt"
    target = _target(settings, tmp_path / "never")
    with pytest.raises(EngineError) as err:
        restore_backup(bad, target, identity, public_keys=trust(settings))
    assert err.value.code == "backup_corrupt"
    assert not target.home.exists() or not any(target.home.iterdir())  # nothing decrypted

    # The same damage without the signature file is still caught by authenticated decryption.
    signature_path(bad).unlink()
    with pytest.raises(EngineError) as err:
        verify_backup(bad, trusted, identity, work_dir=tmp_path / "work")
    assert err.value.code == "backup_corrupt"
    assert not list((tmp_path / "work").iterdir())


def test_swapped_or_foreign_signatures_are_refused(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    _populate(client, runner)
    first = create_backup(settings, tmp_path / "a.zip")
    time.sleep(1.1)
    second = create_backup(settings, tmp_path / "b.zip")
    trusted = signing.trusted_keys(settings)

    # b's signature next to a: it describes other bytes.
    swapped = tmp_path / "swap"
    swapped.mkdir()
    (swapped / "a.zip").write_bytes(first.path.read_bytes())
    signature_path(swapped / "a.zip").write_bytes(signature_path(second.path).read_bytes())
    with pytest.raises(EngineError) as err:
        verify_backup(swapped / "a.zip", trusted)
    assert err.value.code == "backup_corrupt"

    # A signature by someone else's key over the right bytes: valid but not trusted.
    other = signing.Signer(Ed25519PrivateKey.generate())
    statement = json.loads(signature_path(first.path).read_text(encoding="utf-8"))["statement"]
    statement = {k: v for k, v in statement.items() if k not in ("format", "key_id", "signed_at")}
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "a.zip").write_bytes(first.path.read_bytes())
    signature_path(foreign / "a.zip").write_text(json.dumps(other.sign(statement)), "utf-8")
    home = ["--home", str(settings.home)]
    assert admin(["verify", str(foreign / "a.zip"), *home, "--require-signature"]) == 1
    target = _target(settings, tmp_path / "r")
    with pytest.raises(EngineError) as err:
        restore_backup(foreign / "a.zip", target, public_keys=trust(settings))
    assert err.value.code == "backup_signature_required"
    assert not target.home.exists() or not any(target.home.iterdir())

    # An archive signature forged to point at another manifest: refused.
    forged = other.sign({**statement, "manifest_sha256": "0" * 64})
    signature_path(foreign / "a.zip").write_text(json.dumps(forged), "utf-8")
    with pytest.raises(EngineError) as err:
        verify_backup(foreign / "a.zip", {**trusted, other.key_id: other.public_raw})
    assert err.value.code == "backup_signature_invalid"


def test_unsigned_archives_need_explicit_permission_and_old_signed_ones_still_restore(
    client: TestClient,
    runner: Runner,
    settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ids = _populate(client, runner)
    before = _snapshot(client, ids)
    made = create_backup(settings, tmp_path / "now.zip")

    # An archive from before P8.5: no signatures at all.
    unsigned = tmp_path / "unsigned.zip"
    _rewrite(made.path, unsigned, lambda n, d: None if n == signing.BACKUP_MEMBER else d)
    home = ["--home", str(settings.home)]
    assert admin(["verify", str(unsigned), *home]) == 0
    assert admin(["verify", str(unsigned), *home, "--require-signature"]) == 1
    capsys.readouterr()
    target = _target(settings, tmp_path / "u")
    with pytest.raises(EngineError) as err:
        restore_backup(unsigned, target)
    assert err.value.code == "backup_signature_required"
    assert not (target.home / "metadata.sqlite").exists()
    done = restore_backup(unsigned, target, allow_unsigned=True)
    assert done["signature_trusted"] is False and done["verification"]["ok"]

    # An archive from P8.5..ADR-027: signed inside, no .sig.json, no recovery section.
    legacy = tmp_path / "legacy.zip"

    def strip_recovery(name: str, data: bytes) -> bytes:
        if name != "manifest.json":
            return data
        m = json.loads(data)
        m.pop("recovery", None)
        return json.dumps(m, indent=2).encode()

    _rewrite(made.path, legacy, strip_recovery)
    manifest_sha = hashlib.sha256(zipfile.ZipFile(legacy).read("manifest.json")).hexdigest()
    envelope = signing.load_signer(settings).sign(
        {"subject": "backup", "manifest_sha256": manifest_sha}
    )
    resigned = tmp_path / "legacy-signed.zip"
    _rewrite(
        legacy,
        resigned,
        lambda n, d: json.dumps(envelope).encode() if n == signing.BACKUP_MEMBER else d,
    )
    restored = _target(settings, tmp_path / "l")
    result = restore_backup(resigned, restored, public_keys=trust(settings))
    assert result["archive_signature"]["present"] is False
    assert result["signature_trusted"] and result["verification"]["ok"]
    state = AppState.build(restored)
    with TestClient(
        create_app(restored, state), headers={"Authorization": f"Bearer {TOKEN}"}
    ) as c2:
        assert _snapshot(c2, ids) == before


def _set_encrypted_flag(raw: bytes, name: str) -> bytes:
    """Mark one member as encrypted in its local and central headers (``zipfile`` clears the
    flag when writing, so it is set in the bytes)."""
    data = bytearray(raw)
    encoded = name.encode()
    for sig, flag_at, name_len_at, name_at in (
        (b"PK\x03\x04", 6, 26, 30),
        (b"PK\x01\x02", 8, 28, 46),
    ):
        pos = data.find(sig)
        while pos != -1:
            n = int.from_bytes(data[pos + name_len_at : pos + name_len_at + 2], "little")
            if bytes(data[pos + name_at : pos + name_at + n]) == encoded:
                data[pos + flag_at] |= 0x1
            pos = data.find(sig, pos + 4)
    return bytes(data)


def test_unsafe_zip_members_are_refused(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    _populate(client, runner)
    made = create_backup(settings, tmp_path / "ok.zip")
    blob = next(n for n in zipfile.ZipFile(made.path).namelist() if n.startswith("blobs/"))

    dup = tmp_path / "dup.zip"
    with zipfile.ZipFile(made.path) as zin, zipfile.ZipFile(dup, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info, zin.read(info.filename))
        with pytest.warns(UserWarning):
            zout.writestr(blob, b"other content")  # a second member of the same name
    link = tmp_path / "link.zip"
    with zipfile.ZipFile(made.path) as zin, zipfile.ZipFile(link, "w") as zout:
        for info in zin.infolist():
            data, member = zin.read(info.filename), info
            if info.filename == blob:
                member = zipfile.ZipInfo(blob)
                member.external_attr = (stat.S_IFLNK | 0o777) << 16
                data = b"../../../etc/passwd"
            zout.writestr(member, data)
    flagged = tmp_path / "flagged.zip"
    flagged.write_bytes(_set_encrypted_flag(made.path.read_bytes(), blob))
    assert zipfile.ZipFile(flagged).getinfo(blob).flag_bits & 0x1
    for bad in (dup, link, flagged):
        with pytest.raises(EngineError) as err:
            verify_backup(bad)
        assert err.value.code == "backup_unsafe", bad.name
        target = _target(settings, tmp_path / f"t-{bad.stem}")
        with pytest.raises(EngineError):
            restore_backup(bad, target, allow_unsigned=True)
        assert not (target.home / "metadata.sqlite").exists()


def test_archives_are_never_overwritten_and_staging_is_private(
    client: TestClient,
    runner: Runner,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _populate(client, runner)
    public, _identity, _ = _keys(tmp_path)
    work = tmp_path / "work"
    enc = _encrypted(settings, public, work)
    dest = tmp_path / "dest"
    dest.mkdir()
    existing = dest / "axiom.zip.enc"
    existing.write_bytes(b"an older backup")
    with pytest.raises(EngineError) as err:
        create_backup(enc, existing)
    assert err.value.code == "backup_exists"
    assert existing.read_bytes() == b"an older backup"

    # A run killed earlier left plaintext behind: swept on the next run.
    stale = work / f"{WORK_PREFIX}killed"
    stale.mkdir()
    (stale / "owner.pid").write_text("999999999", encoding="ascii")
    (stale / "metadata.sqlite").write_bytes(b"plaintext")
    old = time.time() - 2 * 24 * 3600
    os.utime(stale, (old, old))

    seen: dict[str, Path] = {}
    real = backup_crypto.encrypt_file

    def spy(src: Path, dst: Path, recipient: Any) -> dict[str, Any]:
        seen["plain"], seen["sealed"] = src, dst
        assert stat.S_IMODE(src.parent.stat().st_mode) == 0o700 or os.name == "nt"
        return real(src, dst, recipient)

    monkeypatch.setattr(backup_crypto, "encrypt_file", spy)
    report = create_backup(enc, dest / "new.zip.enc")
    assert seen["plain"].is_relative_to(work) and not seen["plain"].is_relative_to(dest)
    assert seen["sealed"].parent == dest  # only ciphertext is written at the destination
    assert not stale.exists()
    assert not list(work.iterdir())
    assert sorted(p.name for p in dest.iterdir()) == [
        "axiom.zip.enc",
        "new.zip.enc",
        "new.zip.enc.sig.json",
    ]
    assert report.recovery is not None


def test_server_mode_refuses_unencrypted_backups_by_default(
    settings: Settings, tmp_path: Path
) -> None:
    server = replace(settings, auth_mode="oidc", backup_encryption="auto", backup_recipient=None)
    with pytest.raises(EngineError) as err:
        create_backup(server, tmp_path / "x.zip")
    assert err.value.code == "backup_encryption_required"
    assert not list(tmp_path.glob("x.zip*"))


def test_recovery_manifest_lists_needs_without_secrets(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    _populate(client, runner)
    made = create_backup(settings, tmp_path / "m.zip")
    manifest = json.loads(zipfile.ZipFile(made.path).read("manifest.json"))
    rec = manifest["recovery"]
    signer = signing.load_signer(settings)
    assert rec["backup_signing_key_id"] == signer.key_id
    assert rec["objects"]["count"] == made.files - 1
    assert rec["worker_pools"] == ["default"]
    assert any(signer.key_id in need for need in rec["restore_needs"])
    text = json.dumps(manifest)
    for secret in (signer.public_b64, TOKEN, settings.secrets_key or "none-set-xyz"):
        if secret != signer.public_b64:
            assert secret not in text
    seed = settings.home / "secrets" / "artifact_signing_key"
    if seed.is_file():
        assert seed.read_text(encoding="utf-8").strip() not in text


# -- restore is checked, and the check finds damage --------------------------------------------
def test_recovery_check_finds_missing_and_corrupt_objects_and_broken_references(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    if settings.database_url:
        pytest.skip("damages a local workspace directly")
    _populate(client, runner)
    made = create_backup(settings, tmp_path / "c.zip")
    target = _target(settings, tmp_path / "r")
    result = restore_backup(made.path, target, public_keys=trust(settings))
    assert result["verification"]["ok"]

    blobs = sorted((target.home / "blobs").rglob("*"))
    files = [b for b in blobs if b.is_file()]
    files[0].chmod(stat.S_IWRITE | stat.S_IREAD)
    files[0].unlink()
    files[1].chmod(stat.S_IWRITE | stat.S_IREAD)
    files[1].write_bytes(b"not the original content")
    con = sqlite3.connect(target.home / "metadata.sqlite")
    try:
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("UPDATE dataset_versions SET dataset_id = 'no-such-dataset' WHERE rowid = 1")
        con.commit()
    finally:
        con.close()
    report = check_deployment(target, expected_counts=made.counts)
    assert not report["ok"]
    assert report["objects"]["missing"] == 1 and report["objects"]["corrupt"] == 1
    assert any(
        "dataset_versions.dataset_id -> datasets" in k for k in report["foreign_key_orphans"]
    )
    assert report["count_mismatches"] == {}
    assert check_deployment(target, objects="none")["objects"]["checked"] == 0
    assert admin(["recovery-check", "--home", str(target.home)]) == 1


def test_backup_restore_verify_and_prune_are_audited(
    client: TestClient,
    runner: Runner,
    settings: Settings,
    tmp_path: Path,
    *,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _populate(client, runner)
    for name, value in server_storage.env_for(settings).items():
        monkeypatch.setenv(name, value)
    dest = tmp_path / "backups"
    dest.mkdir()
    home = ["--home", str(settings.home)]
    assert admin(["backup", str(dest), *home]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["audited"] and out["restore_needs"]
    archive = Path(out["archive"])
    assert admin(["verify", str(archive), *home, "--require-signature"]) == 0
    capsys.readouterr()
    backups = _events(settings, "admin backup")
    assert backups[-1].outcome == "ok" and backups[-1].target["archive"] == archive.name
    assert _events(settings, "admin backup-verify")[-1].outcome == "ok"

    target = _target(settings, tmp_path / "restored")
    for name, value in server_storage.env_for(target).items():
        monkeypatch.setenv(name, value)
    key = ["--public-key", trust(settings)[0]]
    assert admin(["restore", str(archive), "--home", str(target.home), *key]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored["ok"] and restored["verification"]["ok"] and restored["audited"]
    event = _events(target, "admin restore")[-1]
    assert event.outcome == "ok" and event.target["signature_trusted"] == "True"
    # The restored chain continues the source's and still verifies.
    assert restored["verification"]["audit_chain"]["ok"]

    for name, value in server_storage.env_for(settings).items():
        monkeypatch.setenv(name, value)
    assert admin(["backup-prune", str(dest), *home, "--keep-last", "1", "--confirm"]) == 0
    capsys.readouterr()
    assert _events(settings, "admin backup-prune")[-1].outcome == "ok"


def test_failed_backup_is_recorded_and_audited(
    client: TestClient, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in server_storage.env_for(settings).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AXIOM_BACKUP_ENCRYPTION", "required")
    assert admin(["backup", str(tmp_path / "x.zip"), "--home", str(settings.home)]) == 2
    assert _events(settings, "admin backup")[-1].outcome == "failed"
    engine = engine_for(settings, "admin")
    try:
        with session_scope(make_session_factory(engine), write=False) as s:
            run = s.scalars(select(OpsRun).where(OpsRun.task == "backup")).one()
            assert run.outcome == "failed"
    finally:
        engine.dispose()


# -- off-site copies ---------------------------------------------------------------------------
class _S3Error(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class StubOffsiteS3:
    """Enough of S3 for the off-site rules: versioning, Object Lock, sha256 metadata."""

    def __init__(self, *, versioning: str = "Enabled", lock: bool = True) -> None:
        self.versioning = versioning
        self.lock = lock
        self.objects: dict[str, dict[str, Any]] = {}
        self.ignore_lock = False
        self.corrupt_reads = False

    def head_bucket(self, Bucket: str) -> dict[str, Any]:  # noqa: N803
        return {}

    def get_bucket_versioning(self, Bucket: str) -> dict[str, Any]:  # noqa: N803
        return {"Status": self.versioning}

    def get_object_lock_configuration(self, Bucket: str) -> dict[str, Any]:  # noqa: N803
        if not self.lock:
            raise _S3Error("ObjectLockConfigurationNotFoundError")
        return {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        obj = self.objects.get(Key)
        if obj is None:
            raise _S3Error("404")
        head = {
            "ContentLength": len(obj["body"]),
            "Metadata": obj["meta"],
            "VersionId": "v1",
            "ServerSideEncryption": obj.get("sse"),
        }
        if obj.get("mode"):
            head["ObjectLockMode"] = obj["mode"]
            head["ObjectLockRetainUntilDate"] = obj["until"]
        return head

    def upload_file(self, Filename: str, Bucket: str, Key: str, **kw: Any) -> None:  # noqa: N803
        extra = kw.get("ExtraArgs", {})
        obj: dict[str, Any] = {
            "body": Path(Filename).read_bytes(),
            "meta": dict(extra.get("Metadata", {})),
            "sse": extra.get("ServerSideEncryption"),
        }
        if not self.ignore_lock and extra.get("ObjectLockMode"):
            obj["mode"] = extra["ObjectLockMode"]
            obj["until"] = extra["ObjectLockRetainUntilDate"]
        self.objects[Key] = obj

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        data = self.objects[Key]["body"]
        if self.corrupt_reads:
            data = data[:-1] + bytes([data[-1] ^ 1])

        class Body:
            def iter_chunks(self, size: int) -> Any:
                yield data

        return {"Body": Body()}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        return {
            "Contents": [
                {"Key": k, "Size": len(v["body"]), "LastModified": dt.datetime.now(dt.UTC)}
                for k, v in sorted(self.objects.items())
                if k.startswith(kw.get("Prefix", ""))
            ],
            "IsTruncated": False,
        }


def _offsite_settings(settings: Settings, **kw: Any) -> Settings:
    values: dict[str, Any] = {
        "backup_s3_bucket": "axiom-offsite",
        "backup_s3_prefix": "prod/",
        "backup_s3_sse": "AES256",
        "backup_s3_lock_mode": "COMPLIANCE",
        "backup_s3_lock_days": 35,
        **kw,
    }
    return replace(settings, **values)


def test_offsite_copies_are_encrypted_locked_verified_and_never_replaced(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    _populate(client, runner)
    public, identity, _ = _keys(tmp_path)
    dest = tmp_path / "backups"
    dest.mkdir()
    enc = _encrypted(settings, public, tmp_path / "work")
    made = create_backup(enc, dest)
    stub = StubOffsiteS3()
    off = Offsite(_offsite_settings(enc), client=stub)

    pushed = off.push(made.path)
    assert pushed["lock_mode"] == "COMPLIANCE" and pushed["locked_until"]
    assert pushed["signature"] is not None
    assert set(stub.objects) == {f"prod/{made.path.name}", f"prod/{made.path.name}.sig.json"}
    with pytest.raises(EngineError) as err:
        off.push(made.path)
    assert err.value.code == "offsite_exists"
    assert off.list()[0] | {"last_modified": None} == {
        "name": made.path.name,
        "bytes": made.archive_bytes,
        "last_modified": None,
        "signature": True,
    }

    # Unencrypted archives never leave the host.
    (tmp_path / "plain").mkdir()
    unencrypted = create_backup(settings, tmp_path / "plain")
    with pytest.raises(EngineError) as err:
        off.push(unencrypted.path)
    assert err.value.code == "offsite_unencrypted"

    # A bucket that silently drops the lock, or has none, or no versioning: refused.
    stub.ignore_lock = True
    time.sleep(1.1)
    later = create_backup(enc, dest)
    with pytest.raises(EngineError) as err:
        off.push(later.path)
    assert err.value.code == "offsite_unlocked"
    for broken in (StubOffsiteS3(lock=False), StubOffsiteS3(versioning="Suspended")):
        with pytest.raises(EngineError) as err:
            Offsite(_offsite_settings(enc), client=broken).push(later.path)
        assert err.value.code == "offsite_unsafe"
        assert broken.objects == {}

    # Pull: checksum-verified; a damaged download is never published.
    pulled = tmp_path / "pulled"
    got = off.pull(made.path.name, pulled)
    assert got["sha256"] == made.archive_sha256 and got["signature"]
    manifest = verify_backup(
        pulled / made.path.name, signing.trusted_keys(settings), identity, work_dir=tmp_path
    )
    assert manifest["contents_checked"] and manifest["archive_signature"]["verified"]
    stub.corrupt_reads = True
    with pytest.raises(EngineError) as err:
        off.pull(made.path.name, tmp_path / "pulled2")
    assert err.value.code == "offsite_corrupt"
    assert not any((tmp_path / "pulled2").iterdir())
    with pytest.raises(EngineError) as err:
        off.pull("../../etc/passwd", pulled)
    assert err.value.code == "offsite_name"


def test_offsite_settings_are_validated(settings: Settings) -> None:
    ok = _offsite_settings(settings).validated()
    assert ok.backup_offsite
    bad: list[dict[str, Any]] = [
        {"backup_s3_bucket": "Bad_Name"},
        {"backup_s3_lock_days": 0},
        {"backup_s3_lock_mode": "", "backup_s3_lock_days": 10},
        {"backup_s3_endpoint": "http://storage.example.org"},
        {"backup_s3_access_key_id": "only-one-half"},
        {"backup_s3_sse": "aws:kms"},
    ]
    for change in bad:
        with pytest.raises(ValueError):
            _offsite_settings(settings, **change).validated()
    with pytest.raises(ValueError):
        replace(
            settings,
            s3_bucket="axiom-data",
            backup_s3_bucket="axiom-data",
            backup_s3_endpoint=settings.s3_endpoint,
        ).validated()
    with pytest.raises(ValueError):
        replace(settings, backup_s3_lock_days=5).validated()


# -- live: off-site bucket with Object Lock, then a clean-environment restore ------------------
@pytest.mark.skipif(
    not (server_storage.ADMIN_URL and server_storage.S3_BUCKET),
    reason="needs PostgreSQL and S3 test services (AXIOM_TEST_DATABASE_URL, AXIOM_TEST_S3_*)",
)
def test_disaster_recovery_drill_from_a_locked_offsite_copy(
    client: TestClient,
    runner: Runner,
    settings: Settings,
    tmp_path: Path,
    *,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Production side: PostgreSQL + S3, encrypted backup, pushed to a separate bucket under
    COMPLIANCE Object Lock (which then refuses deletion). Recovery side: nothing but the
    off-site copy, the offline identity and the deployment's public key, restored into a new
    database and a new object prefix, checked, and served."""
    ids = _populate(client, runner)
    before = _snapshot(client, ids)
    public, _identity, id_file = _keys(tmp_path)
    bucket = f"axiom-dr-{uuid.uuid4().hex[:10]}"
    offsite_env = {
        "AXIOM_BACKUP_S3_BUCKET": bucket,
        "AXIOM_BACKUP_S3_PREFIX": "drill/",
        "AXIOM_BACKUP_S3_ENDPOINT": settings.s3_endpoint,
        "AXIOM_BACKUP_S3_REGION": "us-east-1",
        "AXIOM_BACKUP_S3_ACCESS_KEY_ID": settings.s3_access_key_id or "",
        "AXIOM_BACKUP_S3_SECRET_ACCESS_KEY": settings.s3_secret_access_key or "",
        "AXIOM_BACKUP_S3_SSE": "none",
        "AXIOM_BACKUP_S3_LOCK_MODE": "COMPLIANCE",
        "AXIOM_BACKUP_S3_LOCK_DAYS": "1",
    }
    s3 = server_storage.s3_client(settings)
    s3.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)

    for name, value in {**server_storage.env_for(settings), **offsite_env}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AXIOM_BACKUP_RECIPIENT", public)
    monkeypatch.setenv("AXIOM_BACKUP_ENCRYPTION", "required")
    monkeypatch.setenv("AXIOM_BACKUP_WORK_DIR", str(tmp_path))
    dest = tmp_path / "backups"
    dest.mkdir()
    assert admin(["backup", str(dest), "--home", str(settings.home), "--push"]) == 0
    made = json.loads(capsys.readouterr().out)
    name = Path(made["archive"]).name
    assert made["offsite"]["ok"] and made["offsite"]["lock_mode"] == "COMPLIANCE"
    head = s3.head_object(Bucket=bucket, Key=f"drill/{name}")
    with pytest.raises(Exception) as refused:
        s3.delete_object(Bucket=bucket, Key=f"drill/{name}", VersionId=head["VersionId"])
    assert "AccessDenied" in str(refused.value)
    assert admin(["backup-offsite-check"]) == 0
    capsys.readouterr()

    # --- the recovery site -----------------------------------------------------------------
    clean = _target(settings, tmp_path / "recovered")  # new empty database and object prefix
    for name_, value in {**server_storage.env_for(clean), **offsite_env}.items():
        monkeypatch.setenv(name_, value)
    monkeypatch.delenv("AXIOM_BACKUP_RECIPIENT")
    fetched = tmp_path / "fetched"
    assert admin(["backup-list"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["name"] == name
    assert admin(["backup-pull", name, str(fetched)]) == 0
    capsys.readouterr()
    key = ["--public-key", trust(settings)[0]]
    archive = str(fetched / name)
    assert admin(["verify", archive, "--identity", str(id_file), "--require-signature", *key]) == 0
    capsys.readouterr()
    started = time.monotonic()
    assert (
        admin(["restore", archive, "--home", str(clean.home), "--identity", str(id_file), *key])
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["signature_trusted"]
    assert result["verification"]["objects"]["missing"] == 0
    assert result["verification"]["objects"]["checked"] == made["files"] - 1
    assert result["verification"]["count_mismatches"] == {}
    assert time.monotonic() - started < 300
    state = AppState.build(clean)
    try:
        with TestClient(
            create_app(clean, state), headers={"Authorization": f"Bearer {TOKEN}"}
        ) as c2:
            assert _snapshot(c2, ids) == before
    finally:
        state.engine.dispose()
    assert admin(["recovery-check", "--home", str(clean.home)]) == 0

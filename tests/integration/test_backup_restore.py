"""Backup/restore: a restored workspace preserves snapshots, revisions and metadata."""

from __future__ import annotations

import json
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom_api import backup_crypto, signing
from axiom_api.admin import main as admin
from axiom_api.backup import create_backup, restore_backup, verify_backup
from axiom_api.main import create_app
from axiom_api.persistence.migrate import head_revision
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.worker import Runner
from tests import server_storage
from tests.conftest import FIXTURES, TOKEN, drain
from tests.integration.test_api_workflows import ORDER_TYPES, _document, _import, _project

V1 = "/api/v1"


def _populate(client: TestClient, runner: Runner) -> dict[str, Any]:
    pid = _project(client, "Backed up")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    customers = _import(client, runner, pid, FIXTURES / "customers.csv", "customers")
    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "rev"}).json()
    rev = client.post(
        f"{V1}/workflows/{wf['id']}/revisions", json={"document": _document(orders, customers)}
    ).json()
    job = client.post(f"{V1}/workflow-revisions/{rev['id']}/runs", json={}).json()
    drain(runner)
    assert client.get(f"{V1}/jobs/{job['id']}").json()["state"] == "succeeded"
    return {
        "project": pid,
        "orders": orders,
        "workflow": wf,
        "revision": rev,
        "run_id": job["run_id"],
    }


def _snapshot(client: TestClient, ids: dict[str, Any]) -> dict[str, Any]:
    v = ids["orders"]["latest_version"]["id"]
    return {
        "projects": [p["name"] for p in client.get(f"{V1}/projects").json()["items"]],
        "datasets": sorted(
            (d["name"], d["latest_version"]["digest"], d["latest_version"]["row_count"])
            for d in client.get(f"{V1}/projects/{ids['project']}/datasets").json()["items"]
        ),
        "preview": client.get(f"{V1}/dataset-versions/{v}/preview?limit=100").json()["rows"],
        "profile": client.get(f"{V1}/dataset-versions/{v}/profile").json()["envelope"]["result"],
        "revisions": [
            (r["version_number"], r["graph_digest"])
            for r in client.get(f"{V1}/workflows/{ids['workflow']['id']}/revisions").json()
        ],
        "node_runs": sorted(
            (n["node_id"], n["status"], tuple(o["digest"] for o in n["outputs"]))
            for n in client.get(f"{V1}/runs/{ids['run_id']}/nodes").json()
        ),
        "lineage_links": len(client.get(f"{V1}/dataset-versions/{v}/lineage").json()["links"]),
    }


def trust(settings: Settings) -> list[str]:
    """The backed-up deployment's public signing key, as an operator passes --public-key."""
    return [signing.load_signer(settings, create=False).public_b64]


def _target(settings: Settings, home: Path) -> Settings:
    """Restore target: a new directory (and, with server storage, a new empty database)."""
    return server_storage.apply(
        replace(settings, home=home, service_token=TOKEN), empty_database=True
    )


def test_backup_restore_round_trip(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    ids = _populate(client, runner)
    before = _snapshot(client, ids)
    archive = tmp_path / "backup.zip"
    report = create_backup(settings, archive)  # while the app is live
    assert report.counts["dataset_versions"] == 2 and report.counts["workflow_revisions"] == 1
    assert report.schema_revision == head_revision()
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert "metadata.sqlite" in names and not any(
        "secrets" in n or "service_token" in n for n in names
    )

    restored = _target(settings, tmp_path / "restored")
    result = restore_backup(archive, restored, public_keys=trust(settings))
    assert result["signature_trusted"] and result["verification"]["ok"], result["verification"]
    assert result["verification"]["count_mismatches"] == {}
    assert result["verification"]["objects"]["checked"] == report.files - 1
    assert result["audited"]
    state = AppState.build(restored)
    with TestClient(
        create_app(restored, state), headers={"Authorization": f"Bearer {TOKEN}"}
    ) as c2:
        after = _snapshot(c2, ids)
    assert after == before
    assert before["lineage_links"] > 0 and len(before["node_runs"]) == 7


def test_verify_detects_tampering_and_restore_refuses_unsafe(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    _populate(client, runner)
    archive = tmp_path / "b.zip"
    create_backup(settings, archive)
    assert verify_backup(archive)["format"] == "axiom-backup"

    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(tampered, "w") as dst:
        blob_done = False
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename.startswith("blobs/") and not blob_done:
                data = data[:-1] + bytes([data[-1] ^ 0xFF])
                blob_done = True
            dst.writestr(info, data)
    with pytest.raises(EngineError) as err:
        verify_backup(tampered)
    assert err.value.code == "backup_corrupt"
    with pytest.raises(EngineError):
        restore_backup(tampered, _target(settings, tmp_path / "never"))
    assert not (tmp_path / "never" / "metadata.sqlite").exists()

    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps({"format": "axiom-backup", "format_version": 1, "files": []}),
        )
        zf.writestr("../outside.txt", "x")
    with pytest.raises(EngineError) as err:
        verify_backup(evil)
    assert err.value.code == "backup_unsafe"

    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "keep.txt").write_text("existing", encoding="utf-8")
    with pytest.raises(EngineError) as err:
        restore_backup(archive, _target(settings, occupied))
    assert err.value.code == "restore_target_not_empty"
    assert (occupied / "keep.txt").read_text(encoding="utf-8") == "existing"


def test_admin_cli(
    client: TestClient,
    runner: Runner,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _populate(client, runner)
    archive = tmp_path / "cli.zip"
    for name, value in server_storage.env_for(settings).items():
        monkeypatch.setenv(name, value)
    assert admin(["backup", str(archive), "--home", str(settings.home)]) == 0
    assert admin(["verify", str(archive)]) == 0
    target = _target(settings, tmp_path / "r")
    for name, value in server_storage.env_for(target).items():
        monkeypatch.setenv(name, value)
    key = ["--public-key", trust(settings)[0]]
    assert admin(["restore", str(archive), "--home", str(tmp_path / "r")]) == 1  # untrusted
    assert admin(["restore", str(archive), "--home", str(tmp_path / "r"), *key]) == 0
    assert admin(["restore", str(archive), "--home", str(tmp_path / "r"), *key]) == 2  # not empty


def test_encrypted_backup_round_trip_and_fail_closed(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    """ADR-020: the published archive is ciphertext for the recipient; verify and restore
    need the private key; a wrong key or a damaged file is refused; restore matches."""
    ids = _populate(client, runner)
    before = _snapshot(client, ids)
    id_file = tmp_path / "identity.key"
    public = backup_crypto.generate_identity(id_file)
    identity = backup_crypto.load_identity(id_file)
    enc_settings = replace(settings, backup_recipient=public, backup_encryption="required")

    archive = tmp_path / "backup.zip.enc"
    report = create_backup(enc_settings, archive)
    assert report.encrypted_for == backup_crypto.key_id(
        backup_crypto.load_recipient(public).public_bytes_raw()
    )
    assert backup_crypto.is_encrypted(archive)
    assert not zipfile.is_zipfile(archive)
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("backup")) == [
        "backup.zip.enc",
        "backup.zip.enc.sig.json",
    ]  # no plaintext copy left beside it

    # ADR-028: without the key only the archive signature can be checked, and it is.
    outer_only = verify_backup(archive, signing.trusted_keys(settings))
    assert outer_only["contents_checked"] is False
    assert outer_only["archive_signature"]["verified"] is True
    bare = tmp_path / "bare.zip.enc"
    bare.write_bytes(archive.read_bytes())  # copied without its signature
    with pytest.raises(EngineError) as no_key:
        verify_backup(bare)
    assert no_key.value.code == "backup_key_required"
    other = tmp_path / "other.key"
    backup_crypto.generate_identity(other)
    with pytest.raises(EngineError) as wrong:
        verify_backup(archive, identity=backup_crypto.load_identity(other))
    assert wrong.value.code == "backup_wrong_key"
    manifest = verify_backup(archive, signing.trusted_keys(settings), identity)
    assert manifest["encrypted_for"] == report.encrypted_for
    assert manifest["signature"]["verified"] is True  # the inner archive is still signed
    assert not any(p.name.startswith(".axiom-decrypt-") for p in tmp_path.iterdir())

    damaged = tmp_path / "damaged.enc"
    raw = bytearray(archive.read_bytes())
    raw[-100] ^= 1
    damaged.write_bytes(bytes(raw))
    with pytest.raises(EngineError) as bad:
        verify_backup(damaged, identity=identity)
    assert bad.value.code == "backup_corrupt"

    restored = _target(settings, tmp_path / "restored")
    with pytest.raises(EngineError) as untrusted:  # the signature is checked first
        restore_backup(archive, restored)
    assert untrusted.value.code == "backup_signature_required"
    with pytest.raises(EngineError) as needs_key:
        restore_backup(archive, restored, public_keys=trust(settings))
    assert needs_key.value.code == "backup_key_required"
    assert not (tmp_path / "restored").exists() or not any((tmp_path / "restored").iterdir())
    restore_backup(archive, restored, identity, public_keys=trust(settings))
    assert not any(p.name.startswith(".axiom-decrypt-") for p in (tmp_path / "restored").iterdir())
    state = AppState.build(restored)
    with TestClient(
        create_app(restored, state), headers={"Authorization": f"Bearer {TOKEN}"}
    ) as c2:
        assert _snapshot(c2, ids) == before


def test_required_encryption_without_a_recipient_writes_nothing(
    settings: Settings, tmp_path: Path
) -> None:
    archive = tmp_path / "never.zip"
    with pytest.raises(EngineError) as exc:
        create_backup(replace(settings, backup_encryption="required"), archive)
    assert exc.value.code == "backup_encryption_required"
    assert not archive.exists()


def test_admin_cli_encrypted(
    client: TestClient,
    runner: Runner,
    settings: Settings,
    tmp_path: Path,
    *,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _populate(client, runner)
    id_file = tmp_path / "identity.key"
    assert admin(["backup-keygen", str(id_file)]) == 0
    public = json.loads(capsys.readouterr().out)["public_key"]
    assert admin(["backup-keygen", str(id_file)]) == 2  # never overwrites a key
    for name, value in server_storage.env_for(settings).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AXIOM_BACKUP_RECIPIENT", public)
    monkeypatch.setenv("AXIOM_BACKUP_ENCRYPTION", "required")
    archive = tmp_path / "cli.zip.enc"
    assert admin(["backup", str(archive), "--home", str(settings.home)]) == 0
    assert json.loads(capsys.readouterr().out)["encrypted_for"]
    home = ["--home", str(settings.home)]
    assert admin(["verify", str(archive), *home, "--require-signature"]) == 0  # archive signature
    assert json.loads(capsys.readouterr().out)["contents_checked"] is False
    assert admin(["verify", str(archive), "--identity", str(id_file), *home]) == 0
    assert json.loads(capsys.readouterr().out)["contents_checked"] is True
    target = _target(settings, tmp_path / "r")
    for name, value in server_storage.env_for(target).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AXIOM_BACKUP_IDENTITY_FILE", str(id_file))
    key = ["--public-key", trust(settings)[0]]
    assert admin(["restore", str(archive), "--home", str(tmp_path / "r"), *key]) == 0

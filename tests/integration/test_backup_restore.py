"""Backup/restore: a restored workspace preserves snapshots, revisions and metadata."""

from __future__ import annotations

import json
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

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
    restore_backup(archive, restored)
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
    assert admin(["restore", str(archive), "--home", str(tmp_path / "r")]) == 0
    assert admin(["restore", str(archive), "--home", str(tmp_path / "r")]) == 2  # not empty now

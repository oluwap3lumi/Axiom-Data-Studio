"""P8.5 gate: readiness and token-protected metrics; signed report renders (API and runner),
workflow exports and backups, verified by the API and by ``axiom-admin verify``."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom_api import admin
from axiom_api.backup import create_backup, restore_backup
from axiom_api.main import create_app
from axiom_api.persistence.models import ArtifactSignature
from axiom_api.scheduler import tick
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.worker import Runner
from tests.conftest import TOKEN, drain
from tests.integration.test_backup_restore import _target
from tests.integration.test_scheduler import _revision, _schedule, t

V1 = "/api/v1"
METRICS = "m" * 40


def _ok(r: Any, status: int = 200) -> Any:
    assert r.status_code == status, r.text
    return r.json()


def _app(settings: Settings) -> tuple[TestClient, AppState]:
    state = AppState.build(settings)
    return TestClient(
        create_app(settings, state), headers={"Authorization": f"Bearer {TOKEN}"}
    ), state


def test_ready_and_metrics(settings: Settings, client: TestClient) -> None:
    ready = _ok(client.get(f"{V1}/ready"))
    assert ready["status"] == "ready" and all(ready["checks"].values())
    assert {"database", "schema", "signing_key"} <= set(ready["checks"])
    # No metrics token configured: the endpoint does not exist.
    assert client.get(f"{V1}/metrics").status_code == 404
    assert "/api/v1/metrics" not in json.dumps(client.get(f"{V1}/openapi.json").json())

    c, state = _app(replace(settings, metrics_token=METRICS))
    try:
        with c:
            assert c.get(f"{V1}/metrics").status_code == 404  # service token is not enough
            r = c.get(f"{V1}/metrics", headers={"Authorization": "Bearer " + "x" * 40})
            assert r.status_code == 404
            c.get(f"{V1}/projects")
            r = c.get(f"{V1}/metrics", headers={"Authorization": f"Bearer {METRICS}"})
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
            body = r.text
            assert "axiom_info{" in body and 'mode="local"' in body
            pattern = r'axiom_http_requests_total\{method="GET",route="[^"]*/projects"'
            assert re.search(pattern, body)
            assert "axiom_http_request_duration_seconds_bucket" in body
            assert TOKEN not in body and METRICS not in body
    finally:
        state.engine.dispose()


def test_not_ready_reports_failed_check(settings: Settings) -> None:
    bad = replace(settings, signing_key=base64.b64encode(b"short").decode())
    c, state = _app(bad)
    try:
        with c:
            r = c.get(f"{V1}/ready")
            assert r.status_code == 503
            assert r.json()["checks"]["signing_key"] is False
            assert r.json()["status"] == "not_ready"
    finally:
        state.engine.dispose()


def _text_report(client: TestClient, pid: str) -> str:
    rep = client.post(
        f"{V1}/projects/{pid}/reports",
        json={"definition": {"title": "Note", "sections": [{"kind": "text", "body": "Hi."}]}},
    )
    return str(_ok(rep, 201)["id"])


def test_report_renders_are_signed_and_verified(
    client: TestClient, runner: Runner, state: AppState, tmp_path: Path
) -> None:
    pid, _rev = _revision(client, runner)
    rid = _text_report(client, pid)
    render = _ok(client.post(f"{V1}/reports/{rid}/renders"), 201)
    checked = _ok(client.get(f"{V1}/report-renders/{render['id']}/verify"))
    assert checked["verified"] and len(checked["signatures"]) == 3
    assert all(s["verified"] and s["key_trusted"] for s in checked["signatures"])

    key = _ok(client.get(f"{V1}/signing-key"))
    assert key["algorithm"] == "ed25519" and key["key_id"] in key["trusted_key_ids"]
    html_id = next(
        s["artifact_id"]
        for s in checked["signatures"]
        if _ok(client.get(f"{V1}/artifacts/{s['artifact_id']}/signature"))["statement"][
            "artifact_kind"
        ]
        == "report_html"
    )
    envelope = _ok(client.get(f"{V1}/artifacts/{html_id}/signature"))
    assert envelope["key_id"] == key["key_id"] and "private" not in json.dumps(envelope)

    # Detached check outside the API, with only the public key.
    html = tmp_path / "report.html"
    html.write_bytes(client.get(f"{V1}/report-renders/{render['id']}/export").content)
    sig = tmp_path / "report.html.sig.json"
    sig.write_text(json.dumps(envelope), encoding="utf-8")
    args = ["verify", str(html), "--signature", str(sig), "--home", str(tmp_path / "empty")]
    assert admin.main([*args, "--public-key", key["public_key"], "--require-signature"]) == 0
    assert admin.main([*args, "--require-signature"]) == 1  # key not trusted there
    html.write_bytes(html.read_bytes() + b"<!-- edited -->")
    assert admin.main([*args, "--public-key", key["public_key"]]) == 1

    # A stored signature that was altered no longer verifies.
    with state.sessions() as s:
        row = s.get(ArtifactSignature, html_id)
        assert row is not None
        env = dict(row.envelope)
        env["statement"] = {**env["statement"], "size": 1}
        row.envelope = env
        s.commit()
    out = _ok(client.get(f"{V1}/artifacts/{html_id}/verification"))
    assert out["signed"] and not out["signature_valid"] and not out["verified"]

    # A scheduled render runs in the runner; the runner signs it after the job finishes.
    _schedule(client, state, pid, rid, start=t(2026, 7, 6), kind="report")
    assert tick(state.sessions, t(2026, 7, 6, 8, 1)).started == ["2026-07-06T09:00"]
    drain(runner)
    renders = _ok(client.get(f"{V1}/reports/{rid}"))["renders"]
    scheduled = next(r for r in renders if r["run_id"])
    sigs = _ok(client.get(f"{V1}/report-renders/{scheduled['id']}/verify"))["signatures"]
    assert len(sigs) == 3 and all(s["verified"] for s in sigs)

    unsigned = _ok(client.get(f"{V1}/artifacts/{_any_unsigned(client, pid)}/verification"))
    assert unsigned == {**unsigned, "signed": False, "verified": False}


def _any_unsigned(client: TestClient, pid: str) -> str:
    ds = _ok(client.get(f"{V1}/projects/{pid}/datasets"))
    return str(ds["items"][0]["latest_version"]["normalized_artifact"]["id"])


def test_workflow_export_and_backup_signatures(
    client: TestClient, runner: Runner, settings: Settings, tmp_path: Path
) -> None:
    _pid, rev = _revision(client, runner)
    r = client.post(f"{V1}/workflow-revisions/{rev}/exports", json={})
    assert r.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert "axiom-signature.json" in names
    bundle = tmp_path / "export.zip"
    bundle.write_bytes(r.content)
    home = ["--home", str(settings.home)]
    assert admin.main(["verify", str(bundle), *home, "--require-signature"]) == 0

    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(bundle) as src, zipfile.ZipFile(tampered, "w") as dst:
        for n in src.namelist():
            data = src.read(n)
            dst.writestr(n, data + b"\n# changed\n" if n == "run.py" else data)
    assert admin.main(["verify", str(tampered), *home]) == 1

    archive = tmp_path / "backup.zip"
    create_backup(settings, archive)
    assert "manifest.sig.json" in zipfile.ZipFile(archive).namelist()
    assert admin.main(["verify", str(archive), *home, "--require-signature"]) == 0

    forged = tmp_path / "forged.zip"
    with zipfile.ZipFile(archive) as src, zipfile.ZipFile(forged, "w") as dst:
        for n in src.namelist():
            data = src.read(n)
            if n == "manifest.sig.json":
                env = json.loads(data)
                env["statement"]["manifest_sha256"] = "0" * 64
                data = json.dumps(env).encode()
            dst.writestr(n, data)
    assert admin.main(["verify", str(forged), *home]) == 1

    # ADR-028: a machine without the key refuses the restore unless told which key to trust
    # (or, knowingly, --allow-unsigned); nothing is written before that check.
    target = _target(settings, tmp_path / "restored")  # with server storage: an empty database
    with pytest.raises(EngineError) as untrusted:
        restore_backup(archive, target)
    assert untrusted.value.code == "backup_signature_required"
    assert not (target.home / "metadata.sqlite").exists()
    restored = restore_backup(archive, target, allow_unsigned=True)
    assert restored["signature"]["signed"] and not restored["signature"]["key_trusted"]
    assert restored["signature_trusted"] is False
    if os.name == "posix":
        assert not (target.home / "secrets" / "artifact_signing_key").exists()


@pytest.mark.parametrize("cmd", [["signing-key"]])
def test_signing_key_command(cmd: list[str], tmp_path: Path, capsys: Any) -> None:
    assert admin.main([*cmd, "--home", str(tmp_path / "none")]) == 2
    assert "signing_key_missing" in capsys.readouterr().err

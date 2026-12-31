"""ADR-025 runbooks, end to end on a real workspace: rotate the connector key and re-encrypt,
revoke a signing key and re-sign, escrow and recover keys, and the inventory check."""

from __future__ import annotations

import argparse
import base64
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from axiom_api import admin_keys, backup_crypto, secrets_store, signing
from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import (
    ArtifactSignature,
    AuditEvent,
    ConnectorSecret,
    Project,
    Run,
)
from axiom_api.services.catalog import add_artifact
from axiom_api.settings import Settings
from axiom_api.state import AppState

KEY_A = base64.b64encode(b"\x0a" * 32).decode()
KEY_B = base64.b64encode(b"\x0b" * 32).decode()
SIGN_1 = base64.b64encode(b"\x01" * 32).decode()
SIGN_2 = base64.b64encode(b"\x02" * 32).decode()
VALUES = ["warehouse-password-1", "rest-api-token-2", "third-secret-3"]


def _args(**kw: Any) -> argparse.Namespace:
    return argparse.Namespace(**{"confirm": False, "revoked_only": False, **kw})


def _run(settings: Settings, cmd: str, capsys: Any, **kw: Any) -> tuple[int, Any]:
    code = admin_keys.run(settings, cmd, _args(**kw))
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip().startswith("{") else out


def _workspace(settings: Settings) -> tuple[AppState, str]:
    state = AppState.build(settings)
    with session_scope(state.sessions) as s:
        project = Project(id=new_id(), name="Keys", name_key=new_id())
        s.add(project)
        s.flush()
        pid = project.id
    return state, pid


def _store_secrets(state: AppState, pid: str) -> list[str]:
    key = secrets_store.load_key(state.settings)
    ids = []
    with session_scope(state.sessions) as s:
        for i, value in enumerate(VALUES):
            sid = new_id()
            blob, kid = secrets_store.encrypt(key, sid, pid, value)
            s.add(
                ConnectorSecret(
                    id=sid,
                    project_id=pid,
                    name=f"s{i}-{sid[:8]}",
                    name_key=f"s{i}-{sid[:8]}",
                    ciphertext=blob,
                    key_id=kid,
                )
            )
            ids.append(sid)
    return ids


def _decrypt_all(state: AppState, settings: Settings) -> list[str]:
    ring = secrets_store.load_keyring(settings)
    with session_scope(state.sessions, write=False) as s:
        rows = s.scalars(select(ConnectorSecret).order_by(ConnectorSecret.name)).all()
        return [
            secrets_store.decrypt(ring, r.id, r.project_id, r.ciphertext, r.key_id) for r in rows
        ]


def test_rotating_the_connector_key_keeps_every_secret_readable(
    settings: Settings, capsys: Any
) -> None:
    old = replace(settings, secrets_key=KEY_A).validated()
    state, pid = _workspace(old)
    _store_secrets(state, pid)
    old_id = secrets_store.key_id(base64.b64decode(KEY_A))
    # Step 1: new current key, old one kept for decryption only.
    rotated = replace(old, secrets_key=KEY_B, secrets_previous_keys=(KEY_A,)).validated()
    assert _decrypt_all(state, rotated) == VALUES
    code, check = _run(rotated, "secrets-check", capsys)
    assert code == 0 and check["stored"]["connector_secrets_by_key"] == {old_id: 3}
    # Step 2: dry run changes nothing; --confirm re-encrypts all of them.
    code, dry = _run(rotated, "secrets-rekey", capsys)
    assert code == 0 and dry["rekeyed"] == 3
    with session_scope(state.sessions, write=False) as s:
        assert set(s.scalars(select(ConnectorSecret.key_id))) == {old_id}
    code, done = _run(rotated, "secrets-rekey", capsys, confirm=True)
    assert code == 0 and done["rekeyed"] == 3 and done["unknown_key"] == {}
    # Step 3: the old key can go; everything still decrypts.
    final = replace(rotated, secrets_previous_keys=()).validated()
    assert _decrypt_all(state, final) == VALUES
    with session_scope(state.sessions, write=False) as s:
        actions = [e.action for e in s.scalars(select(AuditEvent))]
    assert "admin secrets-rekey" in actions
    # Dropping a key too early is caught by the check, not discovered by a failed job.
    _store_secrets_under = replace(final, secrets_key=KEY_A).validated()
    _store_secrets(AppState.build(_store_secrets_under), pid)
    code, check = _run(final, "secrets-check", capsys)
    assert code == 1 and any("not configured" in p for p in check["problems"])
    for value in (KEY_A, KEY_B, *VALUES):
        assert value not in json.dumps(check)


def test_revoking_a_signing_key_and_re_signing(
    settings: Settings, tmp_path: Path, capsys: Any
) -> None:
    first = replace(settings, signing_key=SIGN_1).validated()
    state, pid = _workspace(first)
    signer = signing.load_signer(first)
    arts = []
    with session_scope(state.sessions) as s:
        run = Run(
            id=new_id(),
            project_id=pid,
            kind="report.render",
            status="succeeded",
            parameters={},
            input_manifest={},
            environment={},
        )
        s.add(run)
        s.flush()
        for i in range(2):
            src = tmp_path / f"r{i}.json"
            src.write_text(json.dumps({"report": i}), encoding="utf-8")
            arts.append(
                add_artifact(
                    s,
                    state.store,
                    project_id=pid,
                    path=src,
                    kind="report_json",
                    media_type="application/json",
                    run_id=run.id,
                )
            )
        signing.sign_artifacts(s, signer, arts)
        art_ids = [a.id for a in arts]
    # Compromise of key 1: a new key, key 1 revoked.
    second = replace(first, signing_key=SIGN_2, signing_revoked_keys=(signer.key_id,)).validated()
    with session_scope(state.sessions, write=False) as s:
        art = s.get(type(arts[0]), art_ids[0])
        verdict = signing.verify_artifact(s, second, state.store, art)
    assert (
        verdict["signature_valid"]
        and not verdict["verified"]
        and verdict["reason"] == "key revoked"
    )
    code, check = _run(second, "secrets-check", capsys)
    assert code == 1 and any("revoked key" in p for p in check["problems"])
    code, report = _run(second, "signatures-resign", capsys, revoked_only=True, confirm=True)
    assert code == 0 and report["resigned"] == 2
    with session_scope(state.sessions, write=False) as s:
        new_id_ = signing.load_signer(second).key_id
        assert set(s.scalars(select(ArtifactSignature.key_id))) == {new_id_}
        for aid in art_ids:
            assert signing.verify_artifact(s, second, state.store, s.get(type(arts[0]), aid))[
                "verified"
            ]


def test_key_escrow_is_separate_from_backups_and_recovers_the_keys(
    settings: Settings, tmp_path: Path, capsys: Any
) -> None:
    escrow_id, backup_id = tmp_path / "escrow.key", tmp_path / "backup.key"
    escrow_pub = backup_crypto.generate_identity(escrow_id)
    backup_pub = backup_crypto.generate_identity(backup_id)
    configured = replace(
        settings,
        secrets_key=KEY_B,
        secrets_previous_keys=(KEY_A,),
        signing_key=SIGN_1,
        backup_recipient=backup_pub,
        key_escrow_recipient=escrow_pub,
    ).validated()
    with pytest.raises(ValueError, match="must differ"):
        replace(configured, key_escrow_recipient=backup_pub).validated()
    code, _ = _run(configured, "keys-escrow", capsys, file=str(configured.home / "keys.enc"))
    assert code == 2  # never inside the workspace
    out = tmp_path / "escrow" / "keys.enc"
    out.parent.mkdir()
    code, info = _run(configured, "keys-escrow", capsys, file=str(out))
    assert code == 0 and KEY_B.encode() not in out.read_bytes()
    # The backup identity cannot open it; the escrow identity can.
    code, _ = _run(
        configured,
        "keys-recover",
        capsys,
        file=str(out),
        identity=str(backup_id),
        out=str(tmp_path / "x.json"),
    )
    assert code == 2
    recovered = tmp_path / "recovered.json"
    code, meta = _run(
        configured,
        "keys-recover",
        capsys,
        file=str(out),
        identity=str(escrow_id),
        out=str(recovered),
    )
    assert code == 0 and meta["key_ids"] == info["key_ids"]
    keys = json.loads(recovered.read_text(encoding="utf-8"))
    assert keys["AXIOM_SECRETS_KEY"] == KEY_B and keys["AXIOM_SECRETS_PREVIOUS_KEYS"] == [KEY_A]
    assert keys["AXIOM_SIGNING_KEY"] == SIGN_1


def test_keygen_writes_owner_only_files_outside_the_workspace(
    settings: Settings, tmp_path: Path, capsys: Any
) -> None:
    out = tmp_path / "new-secrets.key"
    code, info = _run(settings, "keygen", capsys, kind="secrets", out=str(out))
    assert code == 0 and info["key_id"] == secrets_store.key_id(
        base64.b64decode(out.read_text().strip())
    )
    code, _ = _run(settings, "keygen", capsys, kind="secrets", out=str(out))
    assert code == 2  # never overwrites
    code, _ = _run(settings, "keygen", capsys, kind="signing", out=str(settings.home / "k"))
    assert code == 2  # never inside the workspace
    code, printed = _run(settings, "keygen", capsys, kind="signing", out=None)
    seed = printed.strip()
    assert code == 0 and len(base64.b64decode(seed)) == 32
    replace(settings, signing_key=seed).validated()

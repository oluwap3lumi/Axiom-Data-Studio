"""ADR-029 gate: audit records are append-only; tampering, missing, reordered, truncated and
replaced records are detected; signed checkpoints kept in a write-once external bucket
reveal a replaced chain; exports verify offline (also without Axiom); retention purges only
what is kept externally; every state-changing admin command is audited."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from axiom_api import admin_audit, audit_trail, signing
from axiom_api.admin import main as admin
from axiom_api.auth import audit
from axiom_api.backup_offsite import Offsite
from axiom_api.main import create_app
from axiom_api.persistence.db import make_session_factory, session_scope
from axiom_api.persistence.models import AuditCheckpoint, AuditEvent, OpsRun
from axiom_api.settings import Settings
from axiom_api.state import AppState
from tests import server_storage
from tests.integration.test_disaster_recovery import StubOffsiteS3
from tests.server_storage import disable_audit_triggers

REPO = Path(__file__).resolve().parents[2]
STANDALONE = REPO / "scripts" / "audit_verify_standalone.py"


def _seed() -> tuple[str, str]:
    key = Ed25519PrivateKey.generate()
    seed = base64.b64encode(key.private_bytes_raw()).decode()
    public = signing.Signer(key).public_b64
    return seed, public


@pytest.fixture
def audited(settings: Settings, state: AppState) -> tuple[Settings, AppState, str]:
    """A workspace with an audit key and an external bucket (stubbed below)."""
    seed, public = _seed()
    s = replace(
        settings,
        audit_signing_key=seed,
        audit_s3_bucket="axiom-audit",
        audit_s3_prefix="prod/",
        audit_s3_sse="AES256",
        audit_s3_lock_mode="COMPLIANCE",
        audit_s3_lock_days=400,
    ).validated()
    return s, state, public


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> StubOffsiteS3:
    stub = StubOffsiteS3()

    def offsite(settings: Settings, wanted: str = "auto") -> Any:
        if wanted == "off" or (wanted == "auto" and not settings.audit_external):
            return None
        return Offsite(settings, client=stub, kind="audit")

    monkeypatch.setattr(admin_audit, "_offsite", offsite)
    return stub


def _events(state: AppState, n: int, start: int = 0) -> None:
    for i in range(start, start + n):
        audit.record(
            state.sessions,
            audit.Event(
                action=f"POST /projects/{{project_id}}/thing-{i}",
                outcome="ok",
                status=201,
                user_id="u-1",
                target={"project_id": "p-1", "n": i},
            ),
        )


def _cli(
    settings: Settings, cmd: str, capsys: pytest.CaptureFixture[str], **kw: Any
) -> tuple[int, Any]:
    defaults: dict[str, Any] = {
        "public_key": [],
        "external": "auto",
        "segments": False,
        "archive": None,
        "report": None,
        "directory": None,
        "from_database": False,
        "older_than_days": None,
        "confirm": False,
    }
    capsys.readouterr()
    code = admin_audit.run(settings, cmd, argparse.Namespace(**{**defaults, **kw}))
    out = capsys.readouterr().out
    try:
        return code, json.loads(out)
    except ValueError:
        return code, out


def _owner(settings: Settings, state: AppState) -> tuple[sessionmaker[Session], Any]:
    """A session factory for a privileged operator: the table owner on PostgreSQL."""
    if settings.database_url:
        engine = server_storage.owner_engine(settings)
        return make_session_factory(engine), engine
    return state.sessions, None


def _kinds(report: dict[str, Any]) -> set[str]:
    return {p["kind"] for p in report["problems"]}


# -- append-only -------------------------------------------------------------------------------
def test_audit_tables_are_append_only_even_for_the_owner(
    audited: tuple[Settings, AppState, str],
    bucket: StubOffsiteS3,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings, state, _ = audited
    _events(state, 3)
    assert _cli(settings, "audit-checkpoint", capsys)[0] == 0
    factory, engine = _owner(settings, state)
    try:
        for statement in (
            "UPDATE audit_events SET outcome = 'denied' WHERE seq = 1",
            "DELETE FROM audit_events WHERE seq = 1",
            "UPDATE audit_checkpoints SET event_seq = 1",
            "DELETE FROM audit_checkpoints",
        ):
            with pytest.raises(DBAPIError, match="append-only"), session_scope(factory) as s:
                s.execute(text(statement))
        if settings.database_url:
            with pytest.raises(DBAPIError, match="append-only"), session_scope(factory) as s:
                s.execute(text("TRUNCATE audit_events"))
    finally:
        if engine is not None:
            engine.dispose()
    assert _cli(settings, "audit-verify", capsys)[1]["ok"] is True


# -- tampering -----------------------------------------------------------------------------------
def test_modified_missing_and_reordered_events_are_detected(
    audited: tuple[Settings, AppState, str], capsys: pytest.CaptureFixture[str]
) -> None:
    settings, state, _ = audited
    _events(state, 10)
    code, report = _cli(settings, "audit-verify", capsys, external="off")
    assert code == 0 and report["ok"] and report["events"] == 10
    factory, engine = _owner(settings, state)
    try:
        with session_scope(factory) as s:
            disable_audit_triggers(s)
            # 2: an edited field; 4: edited and its own hash recomputed (link to 5 breaks);
            # 6: deleted; 8 and 9: swapped.
            s.execute(text("UPDATE audit_events SET outcome = 'denied' WHERE seq = 2"))
            ev4 = s.get(AuditEvent, 4)
            assert ev4 is not None
            ev4.user_id = "someone-else"
            ev4.hash = audit._digest(ev4.prev_hash, audit._fields(ev4))
            s.execute(text("DELETE FROM audit_events WHERE seq = 6"))
            s.execute(text("UPDATE audit_events SET seq = 1000 WHERE seq = 8"))
            s.execute(text("UPDATE audit_events SET seq = 8 WHERE seq = 9"))
            s.execute(text("UPDATE audit_events SET seq = 9 WHERE seq = 1000"))
    finally:
        if engine is not None:
            engine.dispose()
    code, report = _cli(settings, "audit-verify", capsys, external="off")
    assert code == 1 and not report["ok"] and report["first_bad_seq"] == 2
    found = {(p["kind"], p["seq"]) for p in report["problems"]}
    assert ("modified", 2) in found
    assert ("broken_link", 5) in found and ("modified", 4) not in found
    assert ("missing", 7) in found
    assert ("broken_link", 8) in found or ("modified", 8) in found  # reordered
    with state.sessions() as s:
        assert (
            s.scalars(select(OpsRun).where(OpsRun.task == "audit_verify")).all()[-1].outcome
            == "failed"
        )


# -- checkpoints and the external copy -----------------------------------------------------------
def test_external_checkpoints_reveal_truncation_and_a_replaced_chain(
    audited: tuple[Settings, AppState, str],
    bucket: StubOffsiteS3,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings, state, public = audited
    _events(state, 5)
    code, out = _cli(settings, "audit-checkpoint", capsys)
    assert code == 0 and out["created"]["checkpoint"] == 1 and out["external"]["copied"] == [1]
    _events(state, 4, start=5)
    code, out = _cli(settings, "audit-checkpoint", capsys)
    assert code == 0 and out["created"]["checkpoint"] == 2
    names = sorted(bucket.objects)
    assert (
        "prod/checkpoints/0000000001.json" in names and "prod/checkpoints/0000000002.json" in names
    )
    assert all(o.get("mode") == "COMPLIANCE" for o in bucket.objects.values())  # locked
    cp2_seq = out["created"]["event_seq"]
    code, report = _cli(settings, "audit-verify", capsys, segments=True)
    assert code == 0 and report["ok"], report["problems"]
    assert report["checkpoints"]["external"] == 2 and report["segments_checked"] == 2

    # A verifier elsewhere: trusts only the published public key, not the signing key.
    verifier = replace(settings, audit_signing_key=None, audit_trusted_keys=(public,))
    assert _cli(verifier, "audit-verify", capsys)[1]["ok"] is True
    stranger = replace(settings, audit_signing_key=None, audit_trusted_keys=(_seed()[1],))
    code, report = _cli(stranger, "audit-verify", capsys)
    assert code == 1 and "checkpoint_untrusted" in _kinds(report)

    factory, engine = _owner(settings, state)
    try:
        # Truncation: the newest events, including the one checkpoint 2 signed, removed.
        with session_scope(factory) as s:
            disable_audit_triggers(s)
            s.execute(text("DELETE FROM audit_events WHERE seq >= :s"), {"s": cp2_seq - 1})
        code, report = _cli(settings, "audit-verify", capsys)
        assert code == 1 and "truncated" in _kinds(report)

        # Complete replacement: every event and checkpoint deleted, a new valid chain written,
        # and a checkpoint forged with the API's signing key.
        with session_scope(factory) as s:
            disable_audit_triggers(s)
            s.execute(text("DELETE FROM audit_events"))
            s.execute(text("DELETE FROM audit_checkpoints"))
    finally:
        if engine is not None:
            engine.dispose()
    _events(state, 12, start=100)
    forged = signing.load_signer(settings).sign(
        {"subject": "audit-checkpoint", "checkpoint": 1, "event_seq": 12, "event_hash": "0" * 64}
    )
    with session_scope(state.sessions) as s:
        s.add(
            AuditCheckpoint(
                seq=1,
                at=dt.datetime.now(dt.UTC),
                event_seq=12,
                event_hash="0" * 64,
                envelope=forged,
            )
        )
    # The database alone looks consistent: the chain is intact...
    with state.sessions() as s:
        assert audit.verify_chain(s).ok
    # ...but the external checkpoints show it is not the chain they signed.
    code, report = _cli(settings, "audit-verify", capsys)
    assert code == 1
    assert {"checkpoint_untrusted", "checkpoint_deleted", "history_rewritten"} <= _kinds(report)


def test_checkpoint_refuses_to_sign_a_broken_chain_and_copies_catch_up(
    audited: tuple[Settings, AppState, str],
    bucket: StubOffsiteS3,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings, state, _ = audited
    _events(state, 3)
    bucket.lock = False  # an unsafe bucket: nothing is signed or copied
    code, _ = _cli(settings, "audit-checkpoint", capsys)
    assert code == 1 and not bucket.objects
    with state.sessions() as s:
        assert (
            s.scalars(select(OpsRun).where(OpsRun.task == "audit_checkpoint")).one().outcome
            == "failed"
        )
    bucket.lock = True
    assert _cli(settings, "audit-checkpoint", capsys)[0] == 0
    # The copy of the next checkpoint fails (a put is refused): the checkpoint stays in the
    # database, verification warns, and the next run copies it.
    _events(state, 2, start=3)
    bucket.ignore_lock = True  # the bucket "forgets" the lock: the read-back refuses it
    code, _ = _cli(settings, "audit-checkpoint", capsys)
    assert code == 1
    bucket.ignore_lock = False
    for key in [
        k for k in bucket.objects if "0000000002" in k or k.endswith("-000000000006.jsonl")
    ]:
        del bucket.objects[key]  # the unlocked partial copy is gone (stub only)
    code, report = _cli(settings, "audit-verify", capsys)
    assert report["warnings"] and "not yet copied" in report["warnings"][0]
    code, out = _cli(settings, "audit-checkpoint", capsys)
    assert code == 0 and 2 in out["external"]["copied"]

    # An event not yet covered by a checkpoint is altered: the next run refuses to sign.
    # (Changes before the last checkpoint are audit-verify's to find: history_rewritten.)
    _events(state, 2, start=10)
    with state.sessions() as s:
        newest = s.scalar(select(AuditEvent.seq).order_by(AuditEvent.seq.desc()))
    factory, engine = _owner(settings, state)
    try:
        with session_scope(factory) as s:
            disable_audit_triggers(s)
            s.execute(
                text("UPDATE audit_events SET outcome = 'denied' WHERE seq = :s"), {"s": newest}
            )
    finally:
        if engine is not None:
            engine.dispose()
    code, _ = _cli(settings, "audit-checkpoint", capsys)
    assert code == 1
    with state.sessions() as s:
        assert s.scalar(select(AuditCheckpoint.seq).order_by(AuditCheckpoint.seq.desc())) == 3


# -- export, offline and independent verification ------------------------------------------------
def test_exports_verify_offline_and_with_the_standalone_script(
    audited: tuple[Settings, AppState, str],
    bucket: StubOffsiteS3,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings, state, public = audited
    _events(state, 4)
    _cli(settings, "audit-checkpoint", capsys)
    _events(state, 3, start=4)
    _cli(settings, "audit-checkpoint", capsys)
    for source, kw in (("external", {}), ("database", {"from_database": True})):
        out = tmp_path / source
        code, exported = _cli(settings, "audit-export", capsys, directory=str(out), **kw)
        assert code == 0 and exported["source"] == source
        nobody = replace(
            settings,
            audit_signing_key=None,
            audit_s3_bucket="",
            audit_s3_prefix="",
            audit_s3_sse="",
            audit_s3_lock_mode="",
            audit_s3_lock_days=0,
            database_url=None,
            home=tmp_path / "no-workspace",
        )
        code, report = _cli(nobody, "audit-verify", capsys, archive=str(out), public_key=[public])
        assert code == 0 and report["ok"] and report["trusted_checkpoints"] == 2, report
        standalone = subprocess.run(
            [sys.executable, str(STANDALONE), str(out), "--public-key", public],
            capture_output=True,
            text=True,
            check=False,
        )
        assert standalone.returncode == 0, standalone.stdout + standalone.stderr
        assert json.loads(standalone.stdout)["events"] == report["events"]
    # The two exports are the same evidence, byte for byte.
    for path in (tmp_path / "external").rglob("*.json*"):
        assert (
            path.read_bytes()
            == (tmp_path / "database" / path.relative_to(tmp_path / "external")).read_bytes()
        )

    archive = tmp_path / "external"
    segment = sorted((archive / "segments").iterdir())[0]
    segment.chmod(0o600)
    lines = segment.read_bytes().splitlines(keepends=True)
    segment.write_bytes(lines[0].replace(b'"ok"', b'"denied"') + b"".join(lines[1:]))
    code, report = _cli(settings, "audit-verify", capsys, archive=str(archive), public_key=[public])
    assert code == 1 and "segment_corrupt" in _kinds(report)
    standalone = subprocess.run(
        [sys.executable, str(STANDALONE), str(archive), "--public-key", public],
        capture_output=True,
        text=True,
        check=False,
    )
    assert standalone.returncode == 1
    # A verifier given the wrong public key trusts nothing in the archive.
    code, report = _cli(
        nobody, "audit-verify", capsys, archive=str(archive), public_key=[_seed()[1]]
    )
    assert code == 1 and "checkpoint_untrusted" in _kinds(report)


def test_signed_verification_reports_are_private_and_never_overwritten(
    audited: tuple[Settings, AppState, str],
    bucket: StubOffsiteS3,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings, state, public = audited
    _events(state, 2)
    report_file = tmp_path / "audit-report.json"
    code, report = _cli(settings, "audit-verify", capsys, report=str(report_file))
    assert code == 0 and report["report"]["file"] == str(report_file)
    envelope = json.loads(report_file.read_text(encoding="utf-8"))
    trusted = audit_trail.trusted_keys(
        replace(settings, audit_signing_key=None, audit_trusted_keys=(public,))
    )
    verdict = signing.verify_envelope(envelope, trusted)
    assert verdict.ok and verdict.statement and verdict.statement["report"]["ok"] is True
    if sys.platform != "win32":
        assert report_file.stat().st_mode & 0o077 == 0
    code, _ = _cli(settings, "audit-verify", capsys, report=str(report_file))
    assert code == 2  # report_exists


# -- retention -----------------------------------------------------------------------------------
def test_purge_removes_only_old_events_kept_externally(
    audited: tuple[Settings, AppState, str],
    bucket: StubOffsiteS3,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings, state, _ = audited
    _events(state, 5)
    _cli(settings, "audit-checkpoint", capsys)  # checkpoint 1: events 1-5
    _events(state, 3, start=5)
    _cli(settings, "audit-checkpoint", capsys)  # checkpoint 2: events 6-9 (incl. its own event)
    offsite = admin_audit._offsite(settings)
    trusted = audit_trail.trusted_keys(settings)
    with state.sessions() as s:
        assert audit_trail.purge_plan(s, offsite, trusted, 30)["purge_through"] is None  # too new
        later = dt.datetime.now(dt.UTC) + dt.timedelta(days=45)
        plan = audit_trail.purge_plan(s, offsite, trusted, 30, now=later)
    assert plan["purge_through"]["checkpoint"] == 2
    # Dry run by default; a short retention and a missing external copy are refused.
    assert _cli(settings, "audit-purge", capsys, older_than_days=30)[1]["deleted"] == 0
    assert _cli(settings, "audit-purge", capsys, older_than_days=7)[0] == 2
    no_external = replace(
        settings,
        audit_s3_bucket="",
        audit_s3_prefix="",
        audit_s3_sse="",
        audit_s3_lock_mode="",
        audit_s3_lock_days=0,
    )
    assert _cli(no_external, "audit-purge", capsys, older_than_days=30, confirm=True)[0] == 2

    # Purge through checkpoint 1 only (as if only it were old enough).
    with state.sessions() as s:
        cp1 = s.get(AuditCheckpoint, 1)
        assert cp1 is not None
        through = cp1.event_seq
    from axiom_api.persistence.db import migration_engine_for

    engine = migration_engine_for(settings)
    try:
        assert audit_trail.purge(engine, through) == through
    finally:
        engine.dispose()
    code, report = _cli(settings, "audit-verify", capsys, segments=True)
    assert code == 0 and report["ok"], report["problems"]
    assert report["anchored_at"] == through and report["first_seq"] == through + 1
    # The append-only trigger is back after the purge.
    factory, owner = _owner(settings, state)
    try:
        with pytest.raises(DBAPIError, match="append-only"), session_scope(factory) as s:
            s.execute(text("DELETE FROM audit_events"))
    finally:
        if owner is not None:
            owner.dispose()
    # Purged events are still provable from the external copy.
    assert _cli(settings, "audit-checkpoint", capsys)[0] == 0


# -- coverage ------------------------------------------------------------------------------------
# Every axiom-admin command is either read-only or records an audit event (ADR-029). A new
# command fails this test until it is classified.
READ_ONLY = {
    "signing-key",
    "pools",
    "users",
    "admins",
    "database-check",
    "storage-check",
    "storage-orphans",
    "secrets-check",
    "backup-list",
    "backup-offsite-check",
    "keygen",
    "backup-keygen",
}
AUDITED = {
    "backup": "admin backup",
    "verify": "admin backup-verify",
    "restore": "admin restore",
    "set-pool": "admin set-pool",
    "user-disable": "admin user-disable",
    "user-enable": "admin user-enable",
    "sessions-revoke": "admin sessions-revoke",
    "admin-grant": "admin admin-grant",
    "admin-revoke": "admin admin-revoke",
    "project-owner": "admin project-owner",
    "storage-delete-orphans": "admin storage-delete-orphans",
    "secrets-rekey": "admin secrets-rekey",
    "signatures-resign": "admin signatures-resign",
    "keys-escrow": "admin keys-escrow",
    "keys-recover": "admin keys-recover",
    "backup-prune": "admin backup-prune",
    "backup-push": "admin backup-push",
    "backup-pull": "admin backup-pull",
    "recovery-check": "admin recovery-check",
    "audit-verify": "admin audit-verify",
    "audit-checkpoint": "admin audit-checkpoint",
    "audit-export": "admin audit-export",
    "audit-purge": "admin audit-purge",
}


def test_every_admin_command_is_read_only_or_audited(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        admin(["--no-such-command"])
    with pytest.raises(SystemExit):
        admin(["-h"])
    usage = capsys.readouterr().out
    choices = set(usage.split("{", 1)[1].split("}", 1)[0].split(","))
    assert choices == READ_ONLY | set(AUDITED), (choices - READ_ONLY - set(AUDITED)) or (
        (READ_ONLY | set(AUDITED)) - choices
    )
    sources = "".join(
        p.read_text(encoding="utf-8")
        for p in (REPO / "apps" / "api" / "src" / "axiom_api").glob("*.py")
    )
    for cmd, action in AUDITED.items():
        short = action.removeprefix("admin ")
        assert f'"{action}"' in sources or f'"{short}"' in sources, cmd


def test_data_read_routes_exist_and_admin_events_name_the_operator(
    settings: Settings, state: AppState, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = create_app(settings, state).openapi()["paths"]
    keys = {
        f"{method.upper()} {path.removeprefix('/api/v1')}"
        for path, ops in paths.items()
        for method in ops
    }
    assert keys >= audit.DATA_READ_ROUTES, audit.DATA_READ_ROUTES - keys
    _events(state, 1)
    code, _ = _cli(settings, "audit-verify", capsys, external="off")
    assert code == 0
    with state.sessions() as s:
        event = s.scalars(select(AuditEvent).order_by(AuditEvent.seq.desc())).first()
    assert event is not None and event.action == "admin audit-verify"
    assert event.target["operator"] and event.target["host"] and event.status == 200
    # Sensitive-looking names are masked whatever a caller passes.
    audit.record(
        state.sessions,
        audit.Event("admin x", "ok", 200, target={"password": "p", "api_key": "k", "rows": 3}),
    )
    with state.sessions() as s:
        event = s.scalars(select(AuditEvent).order_by(AuditEvent.seq.desc())).first()
    assert event is not None and event.target["rows"] == "3"
    assert event.target["password"] != "p" and event.target["api_key"] != "k"


def test_audit_settings_are_validated(settings: Settings) -> None:
    seed, public = _seed()
    ok = replace(settings, audit_signing_key=seed, audit_trusted_keys=(public,)).validated()
    assert ok.audit_signing_key
    bad: list[dict[str, Any]] = [
        {"audit_signing_key": "not-base64!"},
        {"audit_trusted_keys": ("short",)},
        {"audit_retention_days": 10},
        {"audit_s3_bucket": "Bad_Name"},
        {"audit_s3_bucket": "axiom-audit", "audit_s3_lock_mode": "COMPLIANCE"},
        {"audit_s3_lock_days": 30},
    ]
    for change in bad:
        with pytest.raises(ValueError):
            replace(settings, **change).validated()
    same = signing.Signer(Ed25519PrivateKey.generate())
    raw = base64.b64encode(same.private.private_bytes_raw()).decode()
    with pytest.raises(ValueError, match="differ"):
        replace(settings, signing_key=raw, audit_signing_key=raw).validated()
    with pytest.raises(ValueError, match="backup bucket"):
        replace(
            settings, audit_s3_bucket="axiom-shared", backup_s3_bucket="axiom-shared"
        ).validated()


# -- live: SeaweedFS with Object Lock ------------------------------------------------------------
@pytest.mark.skipif(
    not (server_storage.ADMIN_URL and server_storage.S3_BUCKET),
    reason="needs PostgreSQL and S3 test services (AXIOM_TEST_DATABASE_URL, AXIOM_TEST_S3_*)",
)
def test_live_external_trail_is_locked_and_reveals_a_replaced_database(
    settings: Settings, state: AppState, capsys: pytest.CaptureFixture[str]
) -> None:
    import uuid

    seed, public = _seed()
    name = f"axiom-audit-{uuid.uuid4().hex[:10]}"
    s3 = server_storage.s3_client(settings)
    s3.create_bucket(Bucket=name, ObjectLockEnabledForBucket=True)
    live = replace(
        settings,
        audit_signing_key=seed,
        audit_s3_bucket=name,
        audit_s3_prefix="trail/",
        audit_s3_endpoint=settings.s3_endpoint,
        audit_s3_region="us-east-1",
        audit_s3_access_key_id=settings.s3_access_key_id,
        audit_s3_secret_access_key=settings.s3_secret_access_key,
        audit_s3_sse="none",
        audit_s3_lock_mode="COMPLIANCE",
        audit_s3_lock_days=1,
    ).validated()
    _events(state, 6)
    code, out = _cli(live, "audit-checkpoint", capsys)
    assert code == 0 and out["external"]["copied"] == [1], out
    key = "trail/checkpoints/0000000001.json"
    head = s3.head_object(Bucket=name, Key=key)
    assert head["ObjectLockMode"] == "COMPLIANCE"
    with pytest.raises(Exception) as refused:
        s3.delete_object(Bucket=name, Key=key, VersionId=head["VersionId"])
    assert "AccessDenied" in str(refused.value)
    code, report = _cli(live, "audit-verify", capsys, segments=True)
    assert code == 0 and report["ok"] and report["segments_checked"] == 1, report

    factory, engine = _owner(live, state)
    try:
        with session_scope(factory) as s:
            disable_audit_triggers(s)
            s.execute(text("DELETE FROM audit_events"))
            s.execute(text("DELETE FROM audit_checkpoints"))
    finally:
        if engine is not None:
            engine.dispose()
    _events(state, 9, start=50)
    verifier = replace(live, audit_signing_key=None, audit_trusted_keys=(public,))
    code, report = _cli(verifier, "audit-verify", capsys)
    assert code == 1
    assert {"checkpoint_deleted", "history_rewritten"} <= _kinds(report), report["problems"]

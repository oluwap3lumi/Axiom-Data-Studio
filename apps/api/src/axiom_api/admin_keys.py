"""``axiom-admin`` secret and key commands (ADR-025, docs/deployment/secrets.md).

uv run axiom-admin keygen secrets|signing [--out FILE]   # a new random key (owner-only file)
uv run axiom-admin secrets-check                         # inventory: sources, key ids, problems
uv run axiom-admin secrets-rekey [--confirm]             # connector secrets -> current key
uv run axiom-admin signatures-resign [--revoked-only] [--confirm]   # signatures -> current key
uv run axiom-admin keys-escrow FILE                      # keys, encrypted for the escrow key
uv run axiom-admin keys-recover FILE --identity ID --out OUT

Nothing here prints a secret value, except ``keygen`` without ``--out`` (to standard output,
for piping into a secret manager) and ``keys-recover`` (to an owner-only file).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import secrets
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from axiom_api.settings import Settings
from axiom_engine import keyfiles
from axiom_engine.errors import EngineError

COMMANDS = (
    "keygen",
    "secrets-check",
    "secrets-rekey",
    "signatures-resign",
    "keys-escrow",
    "keys-recover",
)
ESCROW_FORMAT = "axiom-key-escrow"
HOME_KEY_FILES = ("connector_key", "artifact_signing_key", "model_signing_key", "service_token")


def add_parsers(sub: Any) -> None:
    home = {"help": "workspace (default: AXIOM_HOME or ./.axiom)"}
    k = sub.add_parser("keygen", help="create a new random key (ADR-025)")
    k.add_argument("kind", choices=("secrets", "signing"))
    k.add_argument("--out", help="write to this new owner-only file instead of standard output")
    k.add_argument("--home", **home)
    c = sub.add_parser("secrets-check", help="where each secret comes from, key ids, problems")
    c.add_argument("--home", **home)
    r = sub.add_parser("secrets-rekey", help="re-encrypt connector secrets with the current key")
    r.add_argument("--confirm", action="store_true", help="really re-encrypt (audited)")
    r.add_argument("--home", **home)
    s = sub.add_parser("signatures-resign", help="re-sign stored artifacts with the current key")
    s.add_argument("--revoked-only", action="store_true", help="only signatures by revoked key ids")
    s.add_argument("--confirm", action="store_true", help="really re-sign (audited)")
    s.add_argument("--home", **home)
    e = sub.add_parser(
        "keys-escrow", help="write the deployment's keys, encrypted for AXIOM_KEY_ESCROW_RECIPIENT"
    )
    e.add_argument("file")
    e.add_argument("--home", **home)
    v = sub.add_parser("keys-recover", help="decrypt a key escrow file into an owner-only file")
    v.add_argument("file")
    v.add_argument("--identity", required=True, help="the escrow private key file")
    v.add_argument("--out", required=True)
    v.add_argument("--home", **home)


def run(settings: Settings, cmd: str, args: argparse.Namespace) -> int:
    try:
        if cmd == "keygen":
            return _keygen(settings, args.kind, args.out)
        if cmd == "secrets-check":
            return _check(settings)
        if cmd in ("secrets-rekey", "signatures-resign"):
            return _rewrite(settings, cmd, args)
        if cmd == "keys-escrow":
            return _escrow(settings, Path(args.file))
        return _recover(settings, Path(args.file), Path(args.identity), Path(args.out))
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 2


def _outside_home(settings: Settings, path: Path, what: str) -> Path:
    resolved = path.resolve()
    if resolved.is_relative_to(settings.home.resolve()):
        raise EngineError(
            "key_inside_workspace",
            f"Keep the {what} outside AXIOM_HOME: a key stored with the data it protects "
            "protects nothing once the workspace is copied.",
        )
    return resolved


# -- keygen ----------------------------------------------------------------------------------
def _keygen(settings: Settings, kind: str, out: str | None) -> int:
    raw = secrets.token_bytes(32)  # also an Ed25519 seed: any 32 bytes are valid
    value = base64.b64encode(raw).decode("ascii")
    info: dict[str, str] = {"kind": kind}
    if kind == "signing":
        from axiom_api import signing  # noqa: PLC0415

        signer = signing._from_seed(raw, "The new key")
        info |= {"key_id": signer.key_id, "public_key": signer.public_b64}
    else:
        from axiom_api.secrets_store import key_id  # noqa: PLC0415

        info["key_id"] = key_id(raw)
    if out:
        path = _outside_home(settings, Path(out), "new key")
        if not keyfiles.create_private(path, value + "\n"):
            raise EngineError("key_file_exists", "That file already exists; nothing written.")
        info["file"] = str(path)
        print(json.dumps(info, indent=2))
    else:
        print(json.dumps(info), file=sys.stderr)
        print(value)
    return 0


# -- secrets-check ---------------------------------------------------------------------------
def _check(settings: Settings) -> int:
    from axiom_api import secrets_store, signing  # noqa: PLC0415
    from axiom_api.secret_sources import INVENTORY, looks_like_test_value, source_of  # noqa: PLC0415

    problems: list[str] = []
    rows = []
    for spec in INVENTORY:
        rows.append(
            {
                "name": spec.name,
                "kind": spec.kind,
                "sensitivity": spec.sensitivity,
                "source": source_of(spec.name),
            }
        )
    key_ids: dict[str, Any] = {}
    try:
        ring = secrets_store.load_keyring(settings)
        key_ids["secrets_current"] = ring.current_id
        key_ids["secrets_previous"] = sorted(set(ring.by_id) - {ring.current_id})
    except EngineError as exc:
        key_ids["secrets_current"] = None
        if exc.code != "secrets_key_missing":
            problems.append(f"connector key: {exc.message}")
    try:
        signer = signing.load_signer(settings, create=False)
        key_ids["signing_current"] = signer.key_id
    except EngineError as exc:
        key_ids["signing_current"] = None
        if exc.code != "signing_key_missing":
            problems.append(f"signing key: {exc.message}")
    key_ids["signing_trusted"] = sorted(signing.trusted_keys(settings))
    key_ids["signing_revoked"] = sorted(settings.signing_revoked_keys)
    home_files = {}
    for name in HOME_KEY_FILES:
        path = settings.home / "secrets" / name
        if not (path.exists() or path.is_symlink()):
            continue
        try:
            keyfiles.check_private(path, name)
            home_files[name] = "owner-only"
        except EngineError as exc:
            home_files[name] = exc.code
            problems.append(f"{name}: {exc.message}")
        in_use = {
            "connector_key": not settings.secrets_key,
            "artifact_signing_key": not settings.signing_key,
        }.get(name, True)
        if settings.server_mode and name in ("connector_key", "artifact_signing_key"):
            problems.append(
                f"secrets/{name} is a key stored in the workspace"
                + (" and is unused" if not in_use else "")
                + ": move it to your secret manager (as a current or previous key) and delete it"
            )
    if settings.server_mode and not settings.allow_test_secrets:
        for spec in INVENTORY:
            if spec.kind != "key" and looks_like_test_value(_value(settings, spec.name)):
                problems.append(f"{spec.name} holds a test or placeholder value")
    if settings.backup_recipient and settings.key_escrow_recipient == settings.backup_recipient:
        problems.append("the key escrow and backup recipients are the same key")
    stored = _stored_counts(settings, key_ids, problems)
    out = {
        "mode": "server" if settings.server_mode else "local",
        "secrets": rows,
        "key_ids": key_ids,
        "workspace_key_files": home_files,
        "stored": stored,
        "problems": problems,
    }
    print(json.dumps(out, indent=2))
    return 1 if problems else 0


def _value(settings: Settings, name: str) -> str | None:
    return {
        "AXIOM_SERVICE_TOKEN": settings.service_token,
        "AXIOM_OIDC_CLIENT_SECRET": settings.oidc_client_secret,
        "AXIOM_S3_SECRET_ACCESS_KEY": settings.s3_secret_access_key,
        "AXIOM_BACKUP_S3_SECRET_ACCESS_KEY": settings.backup_s3_secret_access_key,
        "AXIOM_AUDIT_S3_SECRET_ACCESS_KEY": settings.audit_s3_secret_access_key,
        "AXIOM_METRICS_TOKEN": settings.metrics_token,
    }.get(name)


def _stored_counts(settings: Settings, key_ids: dict[str, Any], problems: list[str]) -> Any:
    from axiom_api import secrets_store, signing  # noqa: PLC0415
    from axiom_api.persistence.db import engine_for, make_session_factory, session_scope  # noqa: PLC0415

    if not settings.database_url and not settings.database_path.is_file():
        return None
    engine = engine_for(settings, "admin")
    try:
        with session_scope(make_session_factory(engine), write=False) as s:
            by_secret_key = secrets_store.key_counts(s)
            by_signing_key = signing.signature_counts(s)
    finally:
        engine.dispose()
    readable = {key_ids.get("secrets_current"), *key_ids.get("secrets_previous", [])}
    for kid, n in by_secret_key.items():
        if kid not in readable:
            problems.append(f"{n} connector secret(s) under key {kid}, which is not configured")
    for kid, n in by_signing_key.items():
        if kid in settings.signing_revoked_keys:
            problems.append(f"{n} signature(s) by revoked key {kid}: run signatures-resign")
    return {"connector_secrets_by_key": by_secret_key, "signatures_by_key": by_signing_key}


# -- secrets-rekey / signatures-resign -------------------------------------------------------
def _rewrite(settings: Settings, cmd: str, args: argparse.Namespace) -> int:
    from axiom_api import secrets_store, signing  # noqa: PLC0415
    from axiom_api.auth.audit import cli_event, record  # noqa: PLC0415
    from axiom_api.objectstore import remote_for  # noqa: PLC0415
    from axiom_api.persistence.db import engine_for, make_session_factory, session_scope  # noqa: PLC0415
    from axiom_engine.storage.local import LocalArtifactStore  # noqa: PLC0415

    if not settings.database_url and not settings.database_path.is_file():
        print(f"error: no_workspace: no metadata database in {settings.home}", file=sys.stderr)
        return 2
    engine = engine_for(settings, "admin")
    factory = make_session_factory(engine)
    try:
        with session_scope(factory, write=args.confirm) as s:
            report: Any
            if cmd == "secrets-rekey":
                ring = secrets_store.load_keyring(settings)
                report = secrets_store.rekey(s, ring, dry_run=not args.confirm)
                failed = bool(report.unknown_key)
            else:
                store = LocalArtifactStore(settings.home, remote_for(settings))
                only = frozenset(settings.signing_revoked_keys) if args.revoked_only else None
                report = signing.resign_artifacts(
                    s,
                    signing.load_signer(settings),
                    store,
                    only_keys=only,
                    dry_run=not args.confirm,
                )
                failed = bool(report.content_mismatch)
            if not args.confirm:
                s.rollback()
        if args.confirm:
            summary = {k: v for k, v in asdict(report).items() if isinstance(v, int | str)}
            record(
                factory,
                cli_event(cmd, "partial" if failed else "ok", target=summary),
            )
    finally:
        engine.dispose()
    print(json.dumps(asdict(report), indent=2))
    if not args.confirm:
        print("dry run: nothing changed; add --confirm", file=sys.stderr)
    return 1 if failed else 0


# -- escrow ----------------------------------------------------------------------------------
def _escrow(settings: Settings, out: Path) -> int:
    from axiom_api import backup_crypto, secrets_store, signing  # noqa: PLC0415

    if not settings.key_escrow_recipient:
        raise EngineError(
            "escrow_recipient_missing",
            "Set AXIOM_KEY_ESCROW_RECIPIENT (an X25519 public key from axiom-admin "
            "backup-keygen, different from the backup recipient).",
        )
    out = _outside_home(settings, out, "key escrow file")
    if out.exists():
        raise EngineError("key_file_exists", "That file already exists; nothing written.")
    keys: dict[str, Any] = {}
    ids: dict[str, Any] = {}
    try:
        ring = secrets_store.load_keyring(settings)
        keys["AXIOM_SECRETS_KEY"] = base64.b64encode(ring.current).decode("ascii")
        keys["AXIOM_SECRETS_PREVIOUS_KEYS"] = list(settings.secrets_previous_keys)
        ids["secrets"] = sorted(ring.by_id)
    except EngineError as exc:
        if exc.code != "secrets_key_missing":
            raise
    try:
        signer = signing.load_signer(settings, create=False)
        seed = signer.private.private_bytes_raw()
        keys["AXIOM_SIGNING_KEY"] = base64.b64encode(seed).decode("ascii")
        ids["signing"] = signer.key_id
    except EngineError as exc:
        if exc.code != "signing_key_missing":
            raise
    model_key = settings.home / "secrets" / "model_signing_key"
    if model_key.is_file():
        keys["model_signing_key"] = keyfiles.read_private(model_key, "model signing key")
    if not keys:
        raise EngineError("no_keys", "There are no keys to escrow yet.")
    payload = {
        "format": ESCROW_FORMAT,
        "version": 1,
        "created_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "keys": keys,
        "key_ids": ids,
    }
    recipient = backup_crypto.load_recipient(settings.key_escrow_recipient)
    with tempfile.TemporaryDirectory(prefix="axiom-escrow-") as tmp:
        plain = Path(tmp) / "keys.json"
        keyfiles.create_private(plain, json.dumps(payload))
        partial = out.with_name(out.name + ".partial")
        try:
            header = backup_crypto.encrypt_file(plain, partial, recipient)
            os.chmod(partial, 0o600)
            partial.replace(out)
        finally:
            partial.unlink(missing_ok=True)
    from axiom_api.recovery import audit  # noqa: PLC0415

    audited = audit(
        settings,
        "admin keys-escrow",
        True,
        {
            "recipient": header["recipient"],
            "secrets_keys": len(ids.get("secrets", [])),
            "signing_key": ids.get("signing", ""),
            "model_key": "model_signing_key" in keys,
        },
    )
    print(
        json.dumps(
            {
                "file": str(out),
                "recipient": header["recipient"],
                "key_ids": ids,
                "audited": audited,
            },
            indent=2,
        )
    )
    return 0


def _recover(settings: Settings, src: Path, identity_path: Path, out: Path) -> int:
    from axiom_api import backup_crypto  # noqa: PLC0415

    identity = backup_crypto.load_identity(identity_path)
    out = _outside_home(settings, out, "recovered keys")
    with tempfile.TemporaryDirectory(prefix="axiom-escrow-") as tmp:
        plain = Path(tmp) / "keys.json"
        backup_crypto.decrypt_file(src, plain, identity)
        try:
            payload = json.loads(plain.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise EngineError("escrow_invalid", "This is not a key escrow file.") from exc
        if not isinstance(payload, dict) or payload.get("format") != ESCROW_FORMAT:
            raise EngineError("escrow_invalid", "This is not a key escrow file.")
        if not keyfiles.create_private(out, json.dumps(payload["keys"], indent=2) + "\n"):
            raise EngineError("key_file_exists", "That file already exists; nothing written.")
    from axiom_api.recovery import audit  # noqa: PLC0415

    # On a recovery machine there is usually no database yet: then nothing is recorded here,
    # and the recovery runbook records who recovered the keys.
    audited = audit(
        settings, "admin keys-recover", True, {"created_at": str(payload.get("created_at"))}
    )
    print(
        json.dumps(
            {
                "file": str(out),
                "created_at": payload.get("created_at"),
                "key_ids": payload.get("key_ids"),
                "audited": audited,
            },
            indent=2,
        )
    )
    return 0

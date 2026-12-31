"""Ed25519 signatures on Axiom outputs (P8.5). See ADR-017.

What is signed:

* **Report renders** (``report_json``, ``report_html``, ``report_csv`` artifacts): a stored
  envelope over the artifact's sha256, size, media type, ids and kind.
* **Workflow export bundles**: ``axiom-signature.json`` inside the zip lists the sha256 of
  every other member.
* **Backup archives**: ``manifest.sig.json`` signs the sha256 of ``manifest.json``, which
  already lists the sha256 of every file.

An envelope is ``{"format", "statement", "signature", "public_key", "key_id"}``. The
signature covers ``b"axiom-signature/1\\n" + canonical JSON of the statement`` (sorted keys,
no spaces, UTF-8). Anyone with the public key can verify, without Axiom's secrets.

The key is a per-deployment Ed25519 key: ``AXIOM_SIGNING_KEY`` (32-byte seed, base64), or
``<AXIOM_HOME>/secrets/artifact_signing_key`` created on first use (mode 0600). Several
API hosts must share it through the environment. Public keys of earlier keys can be listed
in ``AXIOM_SIGNING_TRUSTED_KEYS`` so older signatures keep verifying after a rotation.

A signature says "this deployment produced these exact bytes"; it does not make the content
correct, and it is only as trustworthy as the private key is secret. Job processes never
hold the key: the runner signs a run's outputs after the job has finished.

ADR-025: in server mode the key must come from the operator (``AXIOM_SIGNING_KEY`` or
``AXIOM_SIGNING_KEY_FILE``); the generated key file is for local mode only and must be
owner-only. Key ids listed in ``AXIOM_SIGNING_REVOKED_KEYS`` are never trusted, even when a
verifier names the key explicitly: after a compromise anyone can forge ``signed_at``, so every
signature by that key is suspect. ``resign_artifacts`` re-signs stored artifacts with the
current key after checking their content against the recorded digest.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import json
import os
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from sqlalchemy import select
from sqlalchemy.orm import Session

from axiom_api.persistence.models import Artifact, ArtifactSignature
from axiom_api.settings import Settings
from axiom_engine import keyfiles
from axiom_engine.errors import EngineError
from axiom_engine.storage.local import LocalArtifactStore

FORMAT = "axiom-signature/1"
PREFIX = FORMAT.encode() + b"\n"
SIGNED_KINDS = frozenset({"report_json", "report_html", "report_csv"})
ZIP_MEMBER = "axiom-signature.json"
BACKUP_MEMBER = "manifest.sig.json"
_CHUNK = 1024 * 1024


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str, what: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EngineError("signature_malformed", f"The {what} is not valid base64.") from exc


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def key_id(public_raw: bytes) -> str:
    return hashlib.sha256(public_raw).hexdigest()[:16]


def _public_raw(pub: Ed25519PublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


@dataclass(frozen=True)
class Signer:
    private: Ed25519PrivateKey

    @property
    def public_raw(self) -> bytes:
        return _public_raw(self.private.public_key())

    @property
    def public_b64(self) -> str:
        return _b64(self.public_raw)

    @property
    def key_id(self) -> str:
        return key_id(self.public_raw)

    def sign(self, statement: dict[str, Any]) -> dict[str, Any]:
        body = {
            **statement,
            "format": FORMAT,
            "key_id": self.key_id,
            "signed_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        }
        return {
            "format": FORMAT,
            "statement": body,
            "signature": _b64(self.private.sign(PREFIX + canonical(body))),
            "public_key": self.public_b64,
            "key_id": self.key_id,
        }


def _key_path(settings: Settings) -> Path:
    return settings.home / "secrets" / "artifact_signing_key"


def _from_seed(seed: bytes, where: str) -> Signer:
    if len(seed) != 32:
        raise EngineError("signing_key_invalid", f"{where} must hold 32 bytes (base64).")
    return Signer(Ed25519PrivateKey.from_private_bytes(seed))


def load_signer(settings: Settings, *, create: bool = True) -> Signer:
    if settings.signing_key:
        signer = _from_seed(_unb64(settings.signing_key, "signing key"), "AXIOM_SIGNING_KEY")
    elif settings.server_mode:  # also refused by settings validation
        raise EngineError("signing_key_missing", "Server mode needs AXIOM_SIGNING_KEY.")
    else:
        signer = _file_signer(settings, create=create)
    if signer.key_id in settings.signing_revoked_keys:
        raise EngineError("signing_key_revoked", "The signing key is revoked; configure a new one.")
    return signer


def _file_signer(settings: Settings, *, create: bool) -> Signer:
    path = _key_path(settings)
    if path.exists() or path.is_symlink():
        text = keyfiles.read_private(path, "signing key file")
        return _from_seed(_unb64(text, "key"), "The key file")
    if not create:
        raise EngineError("signing_key_missing", "No signing key is configured yet.")
    seed = os.urandom(32)
    if not keyfiles.create_private(path, _b64(seed)):  # created concurrently
        return _file_signer(settings, create=False)
    return _from_seed(seed, "The key file")


class TrustedKeys(dict[str, bytes]):
    """key id -> raw public key, plus the ids that must never be trusted (revoked)."""

    revoked: frozenset[str] = frozenset()


def trusted_keys(settings: Settings, extra: list[str] | None = None) -> TrustedKeys:
    """This deployment's key, earlier keys and explicit ones, minus revoked key ids."""
    out = TrustedKeys()
    out.revoked = frozenset(settings.signing_revoked_keys)
    try:
        signer = load_signer(settings, create=False)
        out[signer.key_id] = signer.public_raw
    except EngineError:
        pass
    for text in [*settings.signing_trusted_keys, *(extra or [])]:
        raw = _unb64(text, "trusted public key")
        if len(raw) != 32:
            raise EngineError("signature_malformed", "A trusted public key must be 32 bytes.")
        if key_id(raw) not in out.revoked:
            out[key_id(raw)] = raw
    return out


@dataclass(frozen=True)
class Verdict:
    """``valid``: the signature matches the statement under the embedded key. ``trusted``:
    that key is one this verifier trusts. Both are needed to rely on a signature."""

    valid: bool
    trusted: bool
    key_id: str | None
    statement: dict[str, Any] | None
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.valid and self.trusted

    def as_dict(self) -> dict[str, Any]:
        st = self.statement or {}
        return {
            "verified": self.ok,
            "signature_valid": self.valid,
            "key_trusted": self.trusted,
            "key_id": self.key_id,
            "signed_at": st.get("signed_at"),
            "reason": self.reason,
        }


def verify_envelope(envelope: Any, trusted: dict[str, bytes]) -> Verdict:
    if not isinstance(envelope, dict) or envelope.get("format") != FORMAT:
        return Verdict(False, False, None, None, "not an Axiom signature")
    statement = envelope.get("statement")
    if not isinstance(statement, dict):
        return Verdict(False, False, None, None, "no statement")
    try:
        public = _unb64(str(envelope.get("public_key", "")), "public key")
        sig = _unb64(str(envelope.get("signature", "")), "signature")
        Ed25519PublicKey.from_public_bytes(public).verify(sig, PREFIX + canonical(statement))
    except (EngineError, ValueError, InvalidSignature):
        return Verdict(False, False, statement.get("key_id"), statement, "signature does not match")
    kid = key_id(public)
    if statement.get("key_id") != kid:
        return Verdict(False, False, kid, statement, "key id does not match the key")
    if kid in getattr(trusted, "revoked", frozenset()):
        return Verdict(True, False, kid, statement, "key revoked")
    trusted_ok = trusted.get(kid) == public
    return Verdict(True, trusted_ok, kid, statement, None if trusted_ok else "key not trusted")


def _file_sha256(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


# --- stored artifacts -----------------------------------------------------------------------
def artifact_statement(art: Artifact) -> dict[str, Any]:
    return {
        "subject": "artifact",
        "artifact_id": art.id,
        "artifact_kind": art.kind,
        "project_id": art.project_id,
        "run_id": art.produced_by_run_id,
        "sha256": art.digest.removeprefix("sha256:"),
        "size": art.byte_size,
        "media_type": art.media_type,
    }


def sign_artifacts(session: Session, signer: Signer, artifacts: list[Artifact]) -> int:
    done = set(
        session.scalars(
            select(ArtifactSignature.artifact_id).where(
                ArtifactSignature.artifact_id.in_([a.id for a in artifacts])
            )
        )
    )
    n = 0
    for art in artifacts:
        if art.id in done or art.kind not in SIGNED_KINDS:
            continue
        session.add(
            ArtifactSignature(
                artifact_id=art.id,
                project_id=art.project_id,
                key_id=signer.key_id,
                envelope=signer.sign(artifact_statement(art)),
            )
        )
        n += 1
    session.flush()
    return n


def sign_run_artifacts(
    session: Session, settings: Settings, store: LocalArtifactStore, run_id: str
) -> int:
    arts = list(
        session.scalars(
            select(Artifact).where(
                Artifact.produced_by_run_id == run_id, Artifact.kind.in_(SIGNED_KINDS)
            )
        )
    )
    if not arts:
        return 0
    return sign_artifacts(session, load_signer(settings), arts)


def verify_artifact(
    session: Session, settings: Settings, store: LocalArtifactStore, art: Artifact
) -> dict[str, Any]:
    """Recompute the content digest from storage and check the stored signature."""
    row = session.get(ArtifactSignature, art.id)
    if row is None:
        return {"signed": False, "verified": False, "reason": "not signed"}
    verdict = verify_envelope(row.envelope, trusted_keys(settings))
    digest, size = _file_sha256(store.resolve(art.locator))
    st = verdict.statement or {}
    matches = (
        st.get("sha256") == digest
        and st.get("size") == size
        and st.get("artifact_id") == art.id
        and st.get("project_id") == art.project_id
    )
    out = {"signed": True, **verdict.as_dict(), "content_matches": matches}
    out["verified"] = verdict.ok and matches
    if verdict.ok and not matches:
        out["reason"] = "content differs from what was signed"
    return out


# --- zip members ----------------------------------------------------------------------------
def sign_files(signer: Signer, files: dict[str, bytes], subject: str, **extra: Any) -> bytes:
    statement = {
        "subject": subject,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())},
        **extra,
    }
    return json.dumps(signer.sign(statement), indent=2, sort_keys=True).encode()


def verify_zip(path: Path, trusted: dict[str, bytes]) -> dict[str, Any]:
    """A workflow export (``axiom-signature.json``) or backup (``manifest.sig.json``)."""
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        if BACKUP_MEMBER in names:
            envelope = json.loads(zf.read(BACKUP_MEMBER))
            verdict = verify_envelope(envelope, trusted)
            manifest = zf.read("manifest.json") if "manifest.json" in names else b""
            st = verdict.statement or {}
            matches = st.get("manifest_sha256") == hashlib.sha256(manifest).hexdigest()
            out = {"subject": "backup", **verdict.as_dict(), "content_matches": matches}
            # The manifest lists every file's checksum; verify_backup checks those.
        elif ZIP_MEMBER in names:
            envelope = json.loads(zf.read(ZIP_MEMBER))
            verdict = verify_envelope(envelope, trusted)
            listed = (verdict.statement or {}).get("files") or {}
            actual = {
                n: hashlib.sha256(zf.read(n)).hexdigest() for n in sorted(names - {ZIP_MEMBER})
            }
            matches = isinstance(listed, dict) and listed == actual
            out = {
                "subject": (verdict.statement or {}).get("subject"),
                **verdict.as_dict(),
                "content_matches": matches,
            }
        else:
            return {"signed": False, "verified": False, "reason": "not signed"}
    out["signed"] = True
    out["verified"] = bool(out["verified"]) and bool(out["content_matches"])
    if out["signature_valid"] and not out["content_matches"]:
        out["reason"] = "content differs from what was signed"
    return out


def verify_detached(path: Path, envelope: Any, trusted: dict[str, bytes]) -> dict[str, Any]:
    """A downloaded artifact with its ``.sig.json`` (from ``GET /artifacts/{id}/signature``)."""
    verdict = verify_envelope(envelope, trusted)
    digest, size = _file_sha256(path)
    st = verdict.statement or {}
    matches = st.get("sha256") == digest and st.get("size") == size
    out = {"signed": True, **verdict.as_dict(), "content_matches": matches}
    out["verified"] = verdict.ok and matches
    if verdict.valid and not matches:
        out["reason"] = "content differs from what was signed"
    return out


@dataclass
class ResignReport:
    current_key_id: str
    total: int = 0
    resigned: int = 0
    current: int = 0
    content_mismatch: list[str] = field(default_factory=list)  # artifact ids


def signature_counts(session: Session) -> dict[str, int]:
    from sqlalchemy import func  # noqa: PLC0415

    rows = session.execute(
        select(ArtifactSignature.key_id, func.count()).group_by(ArtifactSignature.key_id)
    )
    return {str(k): int(n) for k, n in rows}


def resign_artifacts(
    session: Session,
    signer: Signer,
    store: LocalArtifactStore,
    *,
    only_keys: frozenset[str] | None = None,
    dry_run: bool = False,
) -> ResignReport:
    """Replace signatures not made by ``signer`` (or only those by ``only_keys``).

    Each artifact's content is hashed from storage and compared with its recorded digest and
    size first: content that no longer matches is reported and its old signature kept, so a
    re-signing never vouches for altered bytes."""
    report = ResignReport(signer.key_id)
    for row in session.scalars(select(ArtifactSignature).order_by(ArtifactSignature.artifact_id)):
        report.total += 1
        if row.key_id == signer.key_id:
            report.current += 1
            continue
        if only_keys is not None and row.key_id not in only_keys:
            continue
        art = session.get(Artifact, row.artifact_id)
        if art is None:
            continue
        digest, size = _file_sha256(store.resolve(art.locator))
        if digest != art.digest.removeprefix("sha256:") or size != art.byte_size:
            report.content_mismatch.append(art.id)
            continue
        if not dry_run:
            row.envelope = signer.sign(artifact_statement(art))
            row.key_id = signer.key_id
        report.resigned += 1
    session.flush()
    return report

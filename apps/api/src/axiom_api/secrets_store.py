"""Encrypted connector secrets (P8.4).

Passwords and API tokens are stored encrypted in the metadata database with AES-256-GCM
(the ``cryptography`` library). The associated data binds each ciphertext to its secret
id and project, so a ciphertext copied onto another secret or project does not decrypt.

The key comes from ``AXIOM_SECRETS_KEY`` (32 random bytes, base64) or, if that is unset,
from ``<home>/secrets/connector_key``, created with owner-only permissions on first use.
Hosts that share a deployment must use the same key. Each ciphertext records which key made
it (a key id, not the key), so a wrong key is reported as such instead of as corruption.

Secrets are never returned by the API, never logged and never written into job payloads:
the runner decrypts the one secret a connector job needs and hands it to that job only.
Backups contain the ciphertexts but not the key file (like the model signing key).

ADR-025 key rotation: the format is unchanged (``nonce (12) | AES-256-GCM ciphertext+tag``,
associated data ``axiom-secret\n<secret id>\n<project id>``, key id stored beside it). What
changed is that decryption picks the key by that stored id from a keyring: the current key
(``AXIOM_SECRETS_KEY``) and earlier ones (``AXIOM_SECRETS_PREVIOUS_KEYS``). New and rotated
secrets always use the current key; ``rekey`` re-encrypts the rest, after which the earlier
keys can be dropped. In server mode the key must come from the operator (settings refuse a
missing one); the generated key file is for local mode only.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from axiom_api.settings import Settings
from axiom_engine import keyfiles
from axiom_engine.errors import EngineError

KEY_BYTES = 32
NONCE_BYTES = 12
MAX_SECRET_BYTES = 16 * 1024


def _key_path(settings: Settings) -> Path:
    return settings.home / "secrets" / "connector_key"


@dataclass(frozen=True)
class Keyring:
    current: bytes
    by_id: dict[str, bytes]  # current and earlier keys

    @property
    def current_id(self) -> str:
        return key_id(self.current)


def _b64_key(text: str, what: str) -> bytes:
    try:
        key = base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EngineError("secrets_key_invalid", f"{what} is not base64.") from exc
    if len(key) != KEY_BYTES:
        raise EngineError("secrets_key_invalid", f"{what} must be 32 bytes.")
    return key


def load_key(settings: Settings, *, create: bool = True) -> bytes:
    """The current key: ``AXIOM_SECRETS_KEY``, else (local mode) the workspace key file."""
    if settings.secrets_key:
        return _b64_key(settings.secrets_key, "AXIOM_SECRETS_KEY")
    if settings.server_mode:  # also refused by settings validation
        raise EngineError("secrets_key_missing", "Server mode needs AXIOM_SECRETS_KEY.")
    path = _key_path(settings)
    if path.exists() or path.is_symlink():
        return _decode_file(path)
    if not create:
        raise EngineError("secrets_key_missing", "No key for connector secrets is configured.")
    key = secrets.token_bytes(KEY_BYTES)
    if not keyfiles.create_private(path, base64.b64encode(key).decode("ascii")):
        return _decode_file(path)  # created concurrently by another process
    return key


def load_keyring(settings: Settings, *, create: bool = False) -> Keyring:
    current = load_key(settings, create=create)
    by_id = {key_id(current): current}
    for i, text in enumerate(settings.secrets_previous_keys, 1):
        old = _b64_key(text, f"AXIOM_SECRETS_PREVIOUS_KEYS entry {i}")
        by_id.setdefault(key_id(old), old)
    return Keyring(current, by_id)


def _decode_file(path: Path) -> bytes:
    text = keyfiles.read_private(path, "connector key file")
    try:
        return _b64_key(text, "The connector key file")
    except EngineError as exc:
        raise EngineError("secrets_key_invalid", "The connector key file is damaged.") from exc


def key_id(key: bytes) -> str:
    return hashlib.sha256(b"axiom-connector-key\n" + key).hexdigest()[:16]


def _aad(secret_id: str, project_id: str) -> bytes:
    return f"axiom-secret\n{secret_id}\n{project_id}".encode()


def encrypt(key: bytes, secret_id: str, project_id: str, value: str) -> tuple[bytes, str]:
    data = value.encode("utf-8")
    if not data or len(data) > MAX_SECRET_BYTES:
        raise EngineError("secret_invalid", "A secret must be 1 byte to 16 KiB.")
    nonce = secrets.token_bytes(NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, data, _aad(secret_id, project_id)), key_id(key)


def decrypt(
    keys: Keyring | bytes, secret_id: str, project_id: str, blob: bytes, stored_key_id: str
) -> str:
    ring = keys if isinstance(keys, Keyring) else Keyring(keys, {key_id(keys): keys})
    key = ring.by_id.get(stored_key_id)
    if key is None:
        raise EngineError(
            "secrets_key_mismatch",
            f"This secret was stored with key {stored_key_id}, which is neither "
            "AXIOM_SECRETS_KEY nor in AXIOM_SECRETS_PREVIOUS_KEYS; add that key or store the "
            "secret again.",
        )
    try:
        plain = AESGCM(key).decrypt(
            blob[:NONCE_BYTES], blob[NONCE_BYTES:], _aad(secret_id, project_id)
        )
    except InvalidTag as exc:
        raise EngineError("secret_corrupt", "A stored secret failed its integrity check.") from exc
    return plain.decode("utf-8")


@dataclass
class RekeyReport:
    current_key_id: str
    total: int = 0
    rekeyed: int = 0
    already_current: int = 0
    unknown_key: dict[str, int] = field(default_factory=dict)  # key id -> count


def key_counts(session: Session) -> dict[str, int]:
    """Stored secrets per key id (ids only, never keys)."""
    from axiom_api.persistence.models import ConnectorSecret  # noqa: PLC0415

    rows = session.execute(
        select(ConnectorSecret.key_id, func.count()).group_by(ConnectorSecret.key_id)
    )
    return {str(k): int(n) for k, n in rows}


def rekey(session: Session, ring: Keyring, *, dry_run: bool = False) -> RekeyReport:
    """Re-encrypt every secret not under the current key (new nonce, same associated data).

    Runs in the caller's transaction: all secrets move or none do. A secret under a key that
    is not in the keyring is left unchanged and counted, so nothing becomes unreadable."""
    from axiom_api.persistence.models import ConnectorSecret  # noqa: PLC0415

    report = RekeyReport(ring.current_id)
    for row in session.scalars(select(ConnectorSecret).order_by(ConnectorSecret.id)):
        report.total += 1
        if row.key_id == ring.current_id:
            report.already_current += 1
            continue
        if row.key_id not in ring.by_id:
            report.unknown_key[row.key_id] = report.unknown_key.get(row.key_id, 0) + 1
            continue
        value = decrypt(ring, row.id, row.project_id, row.ciphertext, row.key_id)
        if not dry_run:
            row.ciphertext, row.key_id = encrypt(ring.current, row.id, row.project_id, value)
        report.rekeyed += 1
    session.flush()
    return report

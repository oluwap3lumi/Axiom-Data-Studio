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
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import secrets
import stat
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from axiom_api.settings import Settings
from axiom_engine.errors import EngineError

KEY_BYTES = 32
NONCE_BYTES = 12
MAX_SECRET_BYTES = 16 * 1024


def _key_path(settings: Settings) -> Path:
    return settings.home / "secrets" / "connector_key"


def load_key(settings: Settings, *, create: bool = True) -> bytes:
    if settings.secrets_key:
        try:
            key = base64.b64decode(settings.secrets_key, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise EngineError("secrets_key_invalid", "AXIOM_SECRETS_KEY is not base64.") from exc
        if len(key) != KEY_BYTES:
            raise EngineError("secrets_key_invalid", "AXIOM_SECRETS_KEY must be 32 bytes.")
        return key
    path = _key_path(settings)
    if path.is_file():
        if path.is_symlink():
            raise EngineError("unsafe_path", "The connector key is a symbolic link.")
        return _decode_file(path)
    if not create:
        raise EngineError("secrets_key_missing", "No key for connector secrets is configured.")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    except FileExistsError:  # created concurrently by another process
        return _decode_file(path)
    key = secrets.token_bytes(KEY_BYTES)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(base64.b64encode(key).decode("ascii"))
    return key


def _decode_file(path: Path) -> bytes:
    key = base64.b64decode(path.read_text(encoding="ascii").strip())
    if len(key) != KEY_BYTES:
        raise EngineError("secrets_key_invalid", "The connector key file is damaged.")
    return key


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


def decrypt(key: bytes, secret_id: str, project_id: str, blob: bytes, stored_key_id: str) -> str:
    if stored_key_id != key_id(key):
        raise EngineError(
            "secrets_key_mismatch",
            "This secret was stored with a different key; set the deployment's key or "
            "store the secret again.",
        )
    try:
        plain = AESGCM(key).decrypt(
            blob[:NONCE_BYTES], blob[NONCE_BYTES:], _aad(secret_id, project_id)
        )
    except InvalidTag as exc:
        raise EngineError("secret_corrupt", "A stored secret failed its integrity check.") from exc
    return plain.decode("utf-8")

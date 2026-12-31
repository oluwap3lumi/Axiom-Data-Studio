"""Encrypted backup files (ADR-020): an outer encryption layer over the signed backup zip.

Backup hosts hold only the recipient's X25519 *public* key (``AXIOM_BACKUP_RECIPIENT``); the
private key (the "identity") stays offline and is needed only to verify or restore. A server
that is compromised later cannot read the backups it wrote.

File layout::

    MAGIC (10 bytes) | header length (4 bytes, big-endian) | header (JSON) | chunks...

Key: ``HKDF-SHA256(X25519(ephemeral, recipient), salt, info = INFO + ephemeral_pub +
recipient_pub)``, 32 bytes, fresh for every file (a new ephemeral key each time).

Chunks: the plaintext in 64 KiB pieces, each sealed with AES-256-GCM. The 12-byte nonce is a
random 7-byte prefix, the 4-byte chunk counter and one byte that is 1 only on the last chunk;
the associated data is the SHA-256 of magic + header. So chunks cannot be reordered, dropped,
truncated at a chunk boundary or extended, and the header cannot be changed (the STREAM
construction, as used by Tink's AES-GCM-HKDF streaming AEAD).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import struct
from pathlib import Path
from typing import Any, BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from axiom_engine import keyfiles
from axiom_engine.errors import EngineError

MAGIC = b"AXIOMENC1\n"
FORMAT = "axiom-encrypted-backup"
INFO = b"axiom-backup-encryption/1"
CHUNK = 64 * 1024
TAG = 16
MAX_HEADER = 4096
MAX_CHUNKS = 2**32 - 1


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str, what: str, size: int) -> bytes:
    try:
        raw = base64.b64decode(text.strip(), validate=True)
    except (ValueError, TypeError) as exc:
        raise EngineError("backup_key_invalid", f"The {what} is not valid base64.") from exc
    if len(raw) != size:
        raise EngineError("backup_key_invalid", f"The {what} must be {size} bytes.")
    return raw


def key_id(public_raw: bytes) -> str:
    return hashlib.sha256(public_raw).hexdigest()[:16]


def _raw_public(key: X25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def load_recipient(text: str) -> X25519PublicKey:
    return X25519PublicKey.from_public_bytes(_unb64(text, "backup recipient key", 32))


def load_identity(path: Path) -> X25519PrivateKey:
    try:
        keyfiles.check_private(path, "backup identity file")  # owner-only (ADR-025)
        text = path.read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError) as exc:
        raise EngineError("backup_key_invalid", "The backup identity file cannot be read.") from exc
    return X25519PrivateKey.from_private_bytes(_unb64(text, "backup identity", 32))


def generate_identity(path: Path) -> str:
    """Write a new private key (owner-only file, never overwritten); return the public key."""
    key = X25519PrivateKey.generate()
    raw = key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    except FileExistsError as exc:
        raise EngineError("backup_key_exists", "The identity file already exists.") from exc
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(_b64(raw) + "\n")
    return _b64(_raw_public(key.public_key()))


def public_of(identity: X25519PrivateKey) -> str:
    return _b64(_raw_public(identity.public_key()))


def is_encrypted(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def _derive(shared: bytes, salt: bytes, eph_pub: bytes, rcpt_pub: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=INFO + eph_pub + rcpt_pub
    ).derive(shared)


def _nonce(prefix: bytes, counter: int, last: bool) -> bytes:
    if counter > MAX_CHUNKS:
        raise EngineError("backup_too_large", "The backup is too large to encrypt.")
    return prefix + struct.pack(">I", counter) + (b"\x01" if last else b"\x00")


def encrypt_file(src: Path, dst: Path, recipient: X25519PublicKey) -> dict[str, Any]:
    eph = X25519PrivateKey.generate()
    eph_pub, rcpt_pub = _raw_public(eph.public_key()), _raw_public(recipient)
    salt, prefix = os.urandom(32), os.urandom(7)
    aead = AESGCM(_derive(eph.exchange(recipient), salt, eph_pub, rcpt_pub))
    header = {
        "format": FORMAT,
        "version": 1,
        "kem": "X25519-HKDF-SHA256",
        "aead": "AES-256-GCM-STREAM",
        "chunk_size": CHUNK,
        "recipient": key_id(rcpt_pub),
        "ephemeral": _b64(eph_pub),
        "salt": _b64(salt),
        "nonce_prefix": _b64(prefix),
    }
    head = json.dumps(header, sort_keys=True).encode()
    aad = hashlib.sha256(MAGIC + head).digest()
    with src.open("rb") as fin, dst.open("wb") as fout:
        fout.write(MAGIC + struct.pack(">I", len(head)) + head)
        counter = 0
        block = fin.read(CHUNK)
        while True:
            following = fin.read(CHUNK)
            last = not following
            fout.write(aead.encrypt(_nonce(prefix, counter, last), block, aad))
            if last:
                break
            block, counter = following, counter + 1
        fout.flush()
        os.fsync(fout.fileno())
    return header


def _read_header(fh: BinaryIO) -> tuple[dict[str, Any], bytes]:
    if fh.read(len(MAGIC)) != MAGIC:
        raise EngineError("backup_invalid", "This is not an encrypted Axiom backup.")
    raw_len = fh.read(4)
    if len(raw_len) != 4:
        raise EngineError("backup_corrupt", "The encrypted backup is truncated.")
    (length,) = struct.unpack(">I", raw_len)
    if length > MAX_HEADER:
        raise EngineError("backup_invalid", "The encrypted backup header is too large.")
    head = fh.read(length)
    try:
        header: dict[str, Any] = json.loads(head)
    except ValueError as exc:
        raise EngineError("backup_corrupt", "The encrypted backup header is damaged.") from exc
    expected = {
        "format": FORMAT,
        "version": 1,
        "kem": "X25519-HKDF-SHA256",
        "aead": "AES-256-GCM-STREAM",
        "chunk_size": CHUNK,
    }
    if any(header.get(k) != v for k, v in expected.items()):
        raise EngineError("backup_invalid", "Unsupported encrypted backup format.")
    return header, head


def read_header(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        return _read_header(fh)[0]


def decrypt_file(src: Path, dst: Path, identity: X25519PrivateKey) -> dict[str, Any]:
    """Decrypt and authenticate every chunk; ``dst`` is removed if anything fails."""
    try:
        with src.open("rb") as fin:
            header, head = _read_header(fin)
            rcpt_pub = _raw_public(identity.public_key())
            if header.get("recipient") != key_id(rcpt_pub):
                raise EngineError(
                    "backup_wrong_key",
                    "This backup was encrypted for a different key "
                    f"(recipient {str(header.get('recipient'))[:16]}).",
                )
            eph_pub = _unb64(str(header.get("ephemeral", "")), "ephemeral key", 32)
            salt = _unb64(str(header.get("salt", "")), "salt", 32)
            prefix = _unb64(str(header.get("nonce_prefix", "")), "nonce prefix", 7)
            shared = identity.exchange(X25519PublicKey.from_public_bytes(eph_pub))
            aead = AESGCM(_derive(shared, salt, eph_pub, rcpt_pub))
            aad = hashlib.sha256(MAGIC + head).digest()
            with dst.open("wb") as fout:
                counter = 0
                block = fin.read(CHUNK + TAG)
                while True:
                    following = fin.read(CHUNK + TAG)
                    last = not following
                    try:
                        fout.write(aead.decrypt(_nonce(prefix, counter, last), block, aad))
                    except InvalidTag as exc:
                        raise EngineError(
                            "backup_corrupt",
                            "The encrypted backup failed authentication "
                            "(damaged, truncated or altered).",
                        ) from exc
                    if last:
                        break
                    block, counter = following, counter + 1
        return header
    except BaseException:
        dst.unlink(missing_ok=True)
        raise

"""ADR-020 backup encryption format: round trips, tampering, truncation, wrong keys."""

from __future__ import annotations

import json
import os
import stat
import struct
import sys
from pathlib import Path

import pytest

from axiom_api import backup_crypto as bc
from axiom_engine.errors import EngineError


@pytest.fixture
def identity(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "identity.key"
    return path, bc.generate_identity(path)


def _roundtrip(tmp_path: Path, data: bytes, identity: tuple[Path, str]) -> bytes:
    src, enc, out = tmp_path / "plain", tmp_path / "enc", tmp_path / "out"
    src.write_bytes(data)
    bc.encrypt_file(src, enc, bc.load_recipient(identity[1]))
    assert bc.is_encrypted(enc)
    if len(data) >= 64:
        assert data[:64] not in enc.read_bytes()  # no plaintext in the file
    bc.decrypt_file(enc, out, bc.load_identity(identity[0]))
    return out.read_bytes()


@pytest.mark.parametrize("size", [0, 1, bc.CHUNK - 1, bc.CHUNK, bc.CHUNK + 1, 3 * bc.CHUNK + 17])
def test_round_trip_at_chunk_boundaries(
    tmp_path: Path, identity: tuple[Path, str], size: int
) -> None:
    data = os.urandom(size)
    assert _roundtrip(tmp_path, data, identity) == data


def test_each_file_gets_a_fresh_key(tmp_path: Path, identity: tuple[Path, str]) -> None:
    src = tmp_path / "plain"
    src.write_bytes(b"same content" * 1000)
    a, b = tmp_path / "a", tmp_path / "b"
    ha = bc.encrypt_file(src, a, bc.load_recipient(identity[1]))
    hb = bc.encrypt_file(src, b, bc.load_recipient(identity[1]))
    assert ha["ephemeral"] != hb["ephemeral"] and a.read_bytes() != b.read_bytes()


def _sealed(tmp_path: Path, identity: tuple[Path, str], chunks: int = 3) -> tuple[bytes, int]:
    src, enc = tmp_path / "plain", tmp_path / "enc"
    src.write_bytes(os.urandom(chunks * bc.CHUNK))
    bc.encrypt_file(src, enc, bc.load_recipient(identity[1]))
    raw = enc.read_bytes()
    (hlen,) = struct.unpack(">I", raw[len(bc.MAGIC) : len(bc.MAGIC) + 4])
    return raw, len(bc.MAGIC) + 4 + hlen


def _rejects(tmp_path: Path, identity: tuple[Path, str], raw: bytes, code: str) -> None:
    bad, out = tmp_path / "bad", tmp_path / "out"
    bad.write_bytes(raw)
    with pytest.raises(EngineError) as exc:
        bc.decrypt_file(bad, out, bc.load_identity(identity[0]))
    assert exc.value.code == code
    assert not out.exists()  # nothing half-decrypted is left behind


def test_tampering_truncation_reordering_and_extension_are_detected(
    tmp_path: Path, identity: tuple[Path, str]
) -> None:
    raw, body = _sealed(tmp_path, identity)
    block = bc.CHUNK + bc.TAG
    flipped = bytearray(raw)
    flipped[body + 100] ^= 1
    _rejects(tmp_path, identity, bytes(flipped), "backup_corrupt")
    _rejects(tmp_path, identity, raw[: body + 2 * block], "backup_corrupt")  # last chunk dropped
    _rejects(tmp_path, identity, raw[:-5], "backup_corrupt")  # cut inside a chunk
    c = [raw[body + i * block : body + (i + 1) * block] for i in range(3)]
    _rejects(tmp_path, identity, raw[:body] + c[1] + c[0] + c[2], "backup_corrupt")
    _rejects(tmp_path, identity, raw + c[0], "backup_corrupt")  # appended chunk


def test_header_changes_are_detected(tmp_path: Path, identity: tuple[Path, str]) -> None:
    raw, body = _sealed(tmp_path, identity, chunks=1)
    head = json.loads(raw[len(bc.MAGIC) + 4 : body])
    head["note"] = "x"  # any change to the authenticated header
    new = json.dumps(head, sort_keys=True).encode()
    forged = bc.MAGIC + struct.pack(">I", len(new)) + new + raw[body:]
    _rejects(tmp_path, identity, forged, "backup_corrupt")
    head.pop("note")
    head["aead"] = "NONE"
    new = json.dumps(head, sort_keys=True).encode()
    _rejects(
        tmp_path,
        identity,
        bc.MAGIC + struct.pack(">I", len(new)) + new + raw[body:],
        "backup_invalid",
    )
    _rejects(tmp_path, identity, bc.MAGIC + struct.pack(">I", 10**6), "backup_invalid")


def test_a_different_key_cannot_decrypt(tmp_path: Path, identity: tuple[Path, str]) -> None:
    raw, _ = _sealed(tmp_path, identity, chunks=1)
    other = tmp_path / "other.key"
    bc.generate_identity(other)
    bad = tmp_path / "bad"
    bad.write_bytes(raw)
    with pytest.raises(EngineError) as exc:
        bc.decrypt_file(bad, tmp_path / "out", bc.load_identity(other))
    assert exc.value.code == "backup_wrong_key"


def test_identity_files_are_private_and_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "id.key"
    public = bc.generate_identity(path)
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert bc.public_of(bc.load_identity(path)) == public
    with pytest.raises(EngineError, match="already exists"):
        bc.generate_identity(path)


@pytest.mark.parametrize("text", ["not base64!", "AAAA", ""])
def test_invalid_keys_are_refused(tmp_path: Path, text: str) -> None:
    with pytest.raises(EngineError) as exc:
        bc.load_recipient(text)
    assert exc.value.code == "backup_key_invalid"
    path = tmp_path / "bad.key"
    path.write_text(text)
    with pytest.raises(EngineError):
        bc.load_identity(path)


def test_plain_files_are_not_mistaken_for_encrypted(tmp_path: Path) -> None:
    p = tmp_path / "x.zip"
    p.write_bytes(b"PK\x03\x04rest")
    assert not bc.is_encrypted(p)
    assert not bc.is_encrypted(tmp_path / "missing")

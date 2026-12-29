"""P8.5: Ed25519 envelopes: round trip, tampering, trust, rotation and zip members."""

from __future__ import annotations

import base64
import io
import json
import os
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from axiom_api import signing
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError


def _settings(tmp_path: Path, **kw: object) -> Settings:
    return replace(Settings(home=tmp_path / "home"), **kw)  # type: ignore[arg-type]


def _seed() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def test_round_trip_and_tamper(tmp_path: Path) -> None:
    s = _settings(tmp_path, signing_key=_seed())
    signer = signing.load_signer(s)
    env = signer.sign({"subject": "artifact", "sha256": "ab" * 32, "size": 3})
    trusted = signing.trusted_keys(s)
    v = signing.verify_envelope(env, trusted)
    assert v.ok and v.key_id == signer.key_id and len(signer.key_id) == 16
    assert v.statement and v.statement["signed_at"]

    changed = json.loads(json.dumps(env))
    changed["statement"]["size"] = 4
    bad = signing.verify_envelope(changed, trusted)
    assert not bad.valid and not bad.ok and bad.reason == "signature does not match"

    # Swapping in another key and re-signing is valid but not trusted.
    other = signing.load_signer(_settings(tmp_path / "x", signing_key=_seed()))
    forged = other.sign({"subject": "artifact", "sha256": "ab" * 32, "size": 3})
    f = signing.verify_envelope(forged, trusted)
    assert f.valid and not f.trusted and not f.ok and f.reason == "key not trusted"

    # A claimed key id that does not belong to the embedded key is refused.
    lying = json.loads(json.dumps(forged))
    lying["public_key"] = signer.public_b64
    assert not signing.verify_envelope(lying, trusted).valid

    for junk in (None, [], {"format": "x"}, {"format": signing.FORMAT, "statement": 1}):
        assert not signing.verify_envelope(junk, trusted).valid


def test_rotation_keeps_old_signatures_trusted(tmp_path: Path) -> None:
    old = signing.load_signer(_settings(tmp_path, signing_key=_seed()))
    env = old.sign({"subject": "artifact"})
    new_settings = _settings(tmp_path, signing_key=_seed())
    assert not signing.verify_envelope(env, signing.trusted_keys(new_settings)).trusted
    rotated = replace(new_settings, signing_trusted_keys=(old.public_b64,))
    assert signing.verify_envelope(env, signing.trusted_keys(rotated)).ok
    with pytest.raises(EngineError) as e:
        signing.trusted_keys(replace(new_settings, signing_trusted_keys=("AAAA",)))
    assert e.value.code == "signature_malformed"


def test_key_file_created_once_with_owner_only_mode(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    with pytest.raises(EngineError) as e:
        signing.load_signer(s, create=False)
    assert e.value.code == "signing_key_missing"
    first = signing.load_signer(s)
    assert signing.load_signer(s).key_id == first.key_id
    path = s.home / "secrets" / "artifact_signing_key"
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
    with pytest.raises(EngineError) as e:
        signing.load_signer(_settings(tmp_path, signing_key="not base64!"))
    assert e.value.code == "signature_malformed"
    with pytest.raises(EngineError) as e:
        signing.load_signer(_settings(tmp_path, signing_key=base64.b64encode(b"short").decode()))
    assert e.value.code == "signing_key_invalid"


def test_settings_keep_keys_out_of_repr(tmp_path: Path) -> None:
    s = _settings(tmp_path, signing_key="c2VjcmV0", metrics_token="t" * 40)
    assert "c2VjcmV0" not in repr(s) and "t" * 40 not in repr(s)
    with pytest.raises(ValueError, match="AXIOM_METRICS_TOKEN"):
        _settings(tmp_path, metrics_token="short").validated()


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_zip_members(tmp_path: Path) -> None:
    s = _settings(tmp_path, signing_key=_seed())
    signer = signing.load_signer(s)
    files = {"run.py": b"print(1)\n", "README.md": b"# hi\n"}
    files[signing.ZIP_MEMBER] = signing.sign_files(signer, files, "workflow_export")
    good = tmp_path / "good.zip"
    good.write_bytes(_zip(files))
    out = signing.verify_zip(good, signing.trusted_keys(s))
    assert out["verified"] and out["subject"] == "workflow_export"

    changed = dict(files, **{"run.py": b"import os\n"})
    bad = tmp_path / "bad.zip"
    bad.write_bytes(_zip(changed))
    out = signing.verify_zip(bad, signing.trusted_keys(s))
    assert out["signature_valid"] and not out["content_matches"] and not out["verified"]
    assert out["reason"] == "content differs from what was signed"

    extra = dict(files, **{"extra.py": b"x"})
    (tmp_path / "extra.zip").write_bytes(_zip(extra))
    assert not signing.verify_zip(tmp_path / "extra.zip", signing.trusted_keys(s))["verified"]

    (tmp_path / "plain.zip").write_bytes(_zip({"a": b"b"}))
    assert signing.verify_zip(tmp_path / "plain.zip", {})["signed"] is False


def test_detached(tmp_path: Path) -> None:
    s = _settings(tmp_path, signing_key=_seed())
    signer = signing.load_signer(s)
    f = tmp_path / "report.html"
    f.write_bytes(b"<p>42</p>")
    digest, size = signing._file_sha256(f)
    env = signer.sign({"subject": "artifact", "sha256": digest, "size": size})
    assert signing.verify_detached(f, env, signing.trusted_keys(s))["verified"]
    f.write_bytes(b"<p>43</p>")
    out = signing.verify_detached(f, env, signing.trusted_keys(s))
    assert not out["verified"] and not out["content_matches"]

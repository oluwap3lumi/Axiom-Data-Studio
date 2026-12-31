"""ADR-025: secret delivery, key validation, rotation, revocation, key files, log redaction.

Includes the cryptographic review checks: AES-256-GCM nonces are unique and the associated
data binds each ciphertext; backup streams use a fresh key, salt and nonce prefix per file;
Ed25519 signatures are domain-separated and revocation overrides explicit trust.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from axiom_api import backup_crypto, observability, secrets_store, signing
from axiom_api.secret_sources import INVENTORY, read_secret
from axiom_api.settings import Settings, signing_key_id
from axiom_engine import keyfiles
from axiom_engine.errors import EngineError
from tests.conftest import SERVER_KEYS

REPO = Path(__file__).resolve().parents[2]
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
KEY_A = base64.b64encode(b"\x0a" * 32).decode()
KEY_B = base64.b64encode(b"\x0b" * 32).decode()
VALUE = "a-real-looking-secret-value-0123456789"


def _private(path: Path, text: str) -> Path:
    keyfiles.create_private(path, text)
    return path


def _server(tmp_path: Path, **kw: Any) -> Settings:
    base = {
        "auth_mode": "oidc",
        "public_url": "https://axiom.example.org",
        "oidc_issuer": "https://idp.example.org",
        "oidc_client_id": "axiom",
        **SERVER_KEYS,
        "allow_test_secrets": False,
    }
    return replace(Settings(home=tmp_path), **{**base, **kw})


# -- delivery: AXIOM_X or AXIOM_X_FILE --------------------------------------------------------
def test_secrets_come_from_the_variable_or_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AXIOM_METRICS_TOKEN", VALUE)
    assert read_secret("AXIOM_METRICS_TOKEN") == VALUE
    monkeypatch.delenv("AXIOM_METRICS_TOKEN")
    path = _private(tmp_path / "token", VALUE + "\n")  # one trailing newline is dropped
    monkeypatch.setenv("AXIOM_METRICS_TOKEN_FILE", str(path))
    assert read_secret("AXIOM_METRICS_TOKEN") == VALUE
    monkeypatch.setenv("AXIOM_SECRETS_KEY_FILE", str(_private(tmp_path / "k", KEY_A)))
    monkeypatch.setenv(
        "AXIOM_DATABASE_URL_FILE",
        str(_private(tmp_path / "db", "postgresql://a:b@db.example.org/x")),
    )
    settings = Settings.from_env()
    assert settings.metrics_token == VALUE and settings.secrets_key == KEY_A
    assert settings.database_url == "postgresql://a:b@db.example.org/x"
    assert VALUE not in repr(settings) and KEY_A not in repr(settings)


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("both", "not both"),
        ("relative", "absolute"),
        ("missing", "cannot be read"),
        ("empty", "empty"),
        ("directory", "not a regular file"),
    ],
)
def test_bad_secret_files_stop_start_up_without_showing_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: str, message: str
) -> None:
    target = {
        "both": _private(tmp_path / "t", VALUE),
        "relative": Path("relative/token"),
        "missing": tmp_path / "nope",
        "empty": _private(tmp_path / "e", "\n"),
        "directory": tmp_path,
    }[setup]
    if setup == "both":
        monkeypatch.setenv("AXIOM_METRICS_TOKEN", VALUE)
    monkeypatch.setenv("AXIOM_METRICS_TOKEN_FILE", str(target))
    with pytest.raises(ValueError, match=message) as err:
        Settings.from_env()
    assert VALUE not in str(err.value)


@POSIX
def test_a_secret_file_others_can_change_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _private(tmp_path / "t", VALUE)
    path.chmod(0o622)
    monkeypatch.setenv("AXIOM_METRICS_TOKEN_FILE", str(path))
    with pytest.raises(ValueError, match="changed by other users"):
        Settings.from_env()


# -- validation and production failures -------------------------------------------------------
@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"secrets_key": "not base64!"}, "AXIOM_SECRETS_KEY is not valid base64"),
        ({"secrets_key": base64.b64encode(b"short").decode()}, "must be 32 bytes"),
        ({"secrets_key": KEY_A, "secrets_previous_keys": (KEY_A,)}, "repeats"),
        ({"secrets_previous_keys": (KEY_A,)}, "needs AXIOM_SECRETS_KEY"),
        ({"signing_revoked_keys": ("XYZ",)}, "16-hex-digit"),
        ({"backup_recipient": KEY_A, "key_escrow_recipient": KEY_A}, "must differ"),
        ({"signing_key": "abc"}, "AXIOM_SIGNING_KEY"),
    ],
)
def test_malformed_keys_stop_start_up(
    tmp_path: Path, changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        replace(Settings(home=tmp_path), **changes).validated()


def test_a_revoked_current_signing_key_stops_start_up(tmp_path: Path) -> None:
    seed = base64.b64decode(KEY_A)
    with pytest.raises(ValueError, match="REVOKED"):
        replace(
            Settings(home=tmp_path), signing_key=KEY_A, signing_revoked_keys=(signing_key_id(seed),)
        ).validated()


@pytest.mark.parametrize("missing", ["secrets_key", "signing_key"])
def test_server_mode_needs_operator_supplied_keys(tmp_path: Path, missing: str) -> None:
    with pytest.raises(ValueError, match="Server mode needs AXIOM_"):
        _server(tmp_path, **{missing: None}).validated()
    _server(tmp_path).validated()  # both given: fine


@pytest.mark.parametrize(
    "changes",
    [
        {"service_token": "test-only-service-token-0123456789abcdef"},
        {"oidc_client_secret": "test-only-client-secret"},
        {"database_url": "postgresql://axiom:test-only-password@db.example.org/axiom"},
        {"metrics_token": "<never-commit>" + "x" * 32},
    ],
)
def test_server_mode_refuses_test_and_placeholder_secrets(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="test or placeholder") as err:
        _server(tmp_path, **changes).validated()
    assert "test-only-" not in str(err.value).replace("AXIOM_", "")  # names, not values
    _server(tmp_path, allow_test_secrets=True, **changes).validated()


def test_server_mode_never_generates_keys_in_the_workspace(tmp_path: Path) -> None:
    settings = replace(_server(tmp_path), secrets_key=None, signing_key=None)  # unvalidated
    with pytest.raises(EngineError) as err:
        secrets_store.load_key(settings, create=True)
    assert err.value.code == "secrets_key_missing"
    with pytest.raises(EngineError):
        signing.load_signer(settings, create=True)
    assert not (tmp_path / "secrets").exists()


# -- connector-secret keys: AES-256-GCM, rotation ---------------------------------------------
def test_nonces_are_unique_and_associated_data_binds_each_ciphertext() -> None:
    key = b"\x01" * 32
    blobs = [secrets_store.encrypt(key, "s1", "p1", VALUE)[0] for _ in range(2000)]
    nonces = {b[: secrets_store.NONCE_BYTES] for b in blobs}
    assert len(nonces) == 2000  # random 96-bit nonces: a repeat would be a catastrophic bug
    blob, kid = secrets_store.encrypt(key, "s1", "p1", VALUE)
    assert secrets_store.decrypt(key, "s1", "p1", blob, kid) == VALUE
    for sid, pid in (("s2", "p1"), ("s1", "p2")):  # moved onto another secret or project
        with pytest.raises(EngineError) as err:
            secrets_store.decrypt(key, sid, pid, blob, kid)
        assert err.value.code == "secret_corrupt"
    tampered = blob[:-1] + bytes([blob[-1] ^ 1])
    with pytest.raises(EngineError):
        secrets_store.decrypt(key, "s1", "p1", tampered, kid)


def test_rotation_keeps_old_secrets_readable(tmp_path: Path) -> None:
    old = replace(Settings(home=tmp_path), secrets_key=KEY_A).validated()
    blob, kid = secrets_store.encrypt(secrets_store.load_key(old), "s", "p", VALUE)
    rotated = replace(old, secrets_key=KEY_B, secrets_previous_keys=(KEY_A,)).validated()
    ring = secrets_store.load_keyring(rotated)
    assert secrets_store.decrypt(ring, "s", "p", blob, kid) == VALUE
    _blob, new_kid = secrets_store.encrypt(ring.current, "s", "p", VALUE)
    assert new_kid == ring.current_id != kid  # new secrets always use the current key
    dropped = secrets_store.load_keyring(replace(rotated, secrets_previous_keys=()))
    with pytest.raises(EngineError) as err:
        secrets_store.decrypt(dropped, "s", "p", blob, kid)
    assert err.value.code == "secrets_key_mismatch" and kid in err.value.message


# -- backup encryption stream -----------------------------------------------------------------
def test_each_encrypted_backup_has_its_own_key_salt_and_nonces(tmp_path: Path) -> None:
    identity = tmp_path / "id.key"
    public = backup_crypto.generate_identity(identity)
    src = tmp_path / "b.zip"
    src.write_bytes(os.urandom(200_000))  # several chunks
    headers = [
        backup_crypto.encrypt_file(
            src, tmp_path / f"b{i}.enc", backup_crypto.load_recipient(public)
        )
        for i in range(2)
    ]
    for field in ("ephemeral", "salt", "nonce_prefix"):
        assert headers[0][field] != headers[1][field]
    nonces = {backup_crypto._nonce(b"\0" * 7, c, last) for c in range(50) for last in (False, True)}
    assert len(nonces) == 100  # counter and last-chunk flag make every nonce distinct
    out = tmp_path / "plain.zip"
    backup_crypto.decrypt_file(tmp_path / "b0.enc", out, backup_crypto.load_identity(identity))
    assert out.read_bytes() == src.read_bytes()


@POSIX
def test_backup_identity_files_must_be_owner_only(tmp_path: Path) -> None:
    identity = tmp_path / "id.key"
    backup_crypto.generate_identity(identity)
    identity.chmod(0o644)
    with pytest.raises(EngineError) as err:
        backup_crypto.load_identity(identity)
    assert err.value.code == "key_file_permissions"


# -- Ed25519 ----------------------------------------------------------------------------------
def test_signatures_are_domain_separated_and_revocation_beats_trust(tmp_path: Path) -> None:
    settings = replace(Settings(home=tmp_path), signing_key=KEY_A).validated()
    signer = signing.load_signer(settings)
    envelope = signer.sign({"subject": "x"})
    assert signing.verify_envelope(envelope, signing.trusted_keys(settings)).ok
    # The signature covers the format prefix: the bare statement does not verify.
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    with pytest.raises(InvalidSignature):
        Ed25519PublicKey.from_public_bytes(signer.public_raw).verify(
            base64.b64decode(envelope["signature"]), signing.canonical(envelope["statement"])
        )
    # Changing any statement field breaks the signature.
    forged = {**envelope, "statement": {**envelope["statement"], "subject": "y"}}
    assert not signing.verify_envelope(forged, signing.trusted_keys(settings)).valid
    # After rotation the old key is revoked: never trusted, even when named explicitly.
    revoked = replace(
        settings, signing_key=KEY_B, signing_revoked_keys=(signer.key_id,)
    ).validated()
    verdict = signing.verify_envelope(envelope, signing.trusted_keys(revoked, [signer.public_b64]))
    assert verdict.valid and not verdict.trusted and verdict.reason == "key revoked"
    with pytest.raises(EngineError) as err:  # a revoked file key is refused for signing
        signing.load_signer(replace(revoked, signing_key=KEY_A))
    assert err.value.code == "signing_key_revoked"


# -- key files --------------------------------------------------------------------------------
def test_key_files_are_created_owner_only_and_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "k"
    assert keyfiles.create_private(path, "one")
    assert not keyfiles.create_private(path, "two")
    assert keyfiles.read_private(path, "key") == "one"
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o600


@POSIX
@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660])
def test_workspace_keys_others_can_read_are_refused(tmp_path: Path, mode: int) -> None:
    settings = Settings(home=tmp_path)
    secrets_store.load_key(settings)  # creates secrets/connector_key
    signing.load_signer(settings)
    for name in ("connector_key", "artifact_signing_key"):
        (tmp_path / "secrets" / name).chmod(mode)
    with pytest.raises(EngineError) as err:
        secrets_store.load_key(settings)
    assert err.value.code == "key_file_permissions"
    with pytest.raises(EngineError):
        signing.load_signer(settings)


@POSIX
def test_symbolic_link_key_files_are_refused(tmp_path: Path) -> None:
    real = _private(tmp_path / "real", KEY_A)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "connector_key").symlink_to(real)
    with pytest.raises(EngineError) as err:
        secrets_store.load_key(Settings(home=tmp_path))
    assert err.value.code == "unsafe_path"


# -- logs -------------------------------------------------------------------------------------
def test_configured_secrets_are_masked_in_log_lines_and_tracebacks(tmp_path: Path) -> None:
    settings = replace(
        Settings(home=tmp_path),
        metrics_token="metrics-" + "m" * 32,
        database_url="postgresql://app:Pa%24%24word-123@db.example.org/axiom",
    )
    values = observability.secret_values(settings)
    assert "Pa$$word-123" in values and "Pa%24%24word-123" in values
    record = logging.LogRecord(
        "x", logging.ERROR, __file__, 1, "token %s", ("metrics-" + "m" * 32,), None
    )
    try:
        raise RuntimeError("connect to postgresql://app:Pa%24%24word-123@db.example.org/axiom")
    except RuntimeError:
        record.exc_info = sys.exc_info()
    for inner in (observability.TextFormatter(), observability.JsonFormatter("api")):
        line = observability.RedactingFormatter(inner, values).format(record)
        assert "m" * 32 not in line and "Pa%24%24word" not in line and "Pa$$" not in line
        assert observability.REDACTED in line


# -- inventory and repository ------------------------------------------------------------------
def test_every_secret_setting_is_in_the_inventory_and_the_guides() -> None:
    names = {s.name for s in INVENTORY}
    guide = (REPO / "docs" / "deployment" / "secrets.md").read_text(encoding="utf-8")
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    for name in names:
        assert name in guide, name
        assert name in example or name == "ANTHROPIC_API_KEY", name
    hidden = {f.name for f in Settings.__dataclass_fields__.values() if f.repr is False}
    as_env = {"AXIOM_" + h.upper() for h in hidden}
    assert as_env <= names, as_env - names


SECRET_PATTERNS = [
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"AXIOM_(?:SECRETS|SIGNING)_KEY\s*[=:]\s*[\"']?[A-Za-z0-9+/]{43}="),
]
# Fixed, public test values live only in test code and test service configuration.
TEST_PATHS = ("tests/", "deploy/test/", "apps/web/playwright", "apps/web/e2e")


def test_no_secrets_are_committed() -> None:
    try:
        files = subprocess.run(
            ["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True
        ).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    found = []
    for name in files:
        if name.startswith(TEST_PATHS) or not (REPO / name).is_file():
            continue
        try:
            text = (REPO / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        found += [f"{name}: {p.pattern[:30]}" for p in SECRET_PATTERNS if p.search(text)]
    assert found == []


def test_test_keys_are_marked_and_unique_to_tests() -> None:
    for label, value in (
        ("axiom test-only connector key", SERVER_KEYS["secrets_key"]),
        ("axiom test-only signing key", SERVER_KEYS["signing_key"]),
    ):
        assert base64.b64encode(hashlib.sha256(label.encode()).digest()).decode() == value

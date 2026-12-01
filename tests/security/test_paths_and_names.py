from __future__ import annotations

import os
from pathlib import Path

import pytest

from axiom_api.routes.datasets import sanitize_display_name
from axiom_api.security import ensure_service_token
from axiom_api.settings import Settings
from axiom_engine.contracts.schema import quote_ident, quote_literal
from axiom_engine.errors import EngineError
from axiom_engine.storage.local import LocalArtifactStore


@pytest.mark.parametrize(
    "locator",
    [
        "../metadata.sqlite",
        "blobs/sha256/../../secrets/service_token",
        "blobs/sha256/ab/" + "c" * 61,
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "blobs/sha256/AB/" + "c" * 62,
    ],
)
def test_store_rejects_bad_locators(tmp_path: Path, locator: str) -> None:
    store = LocalArtifactStore(tmp_path)
    with pytest.raises(EngineError) as err:
        store.resolve(locator)
    assert err.value.code == "invalid_locator"


def test_store_commit_is_content_addressed_and_idempotent(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    blobs = []
    for _ in range(2):
        staged = store.new_staging_dir() / "f.bin"
        staged.write_bytes(b"same content")
        blobs.append(store.commit_file(staged))
    assert blobs[0] == blobs[1]
    path = store.resolve(blobs[0].locator)
    assert path.read_bytes() == b"same content"
    assert store.verify(blobs[0].locator, blobs[0].digest)
    assert not os.access(path, os.W_OK)  # committed blobs are read-only


def test_staging_removal_confined(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    with pytest.raises(EngineError):
        store.remove_staging_dir(tmp_path / "blobs")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\boot.ini", "boot.ini"),
        ("C%3A%5Cevil%5Corders.csv", "orders.csv"),
        ("na\x00me\r\n.csv", "name.csv"),
        ("", "upload"),
        (None, "upload"),
    ],
)
def test_display_name_sanitized(raw: str | None, expected: str) -> None:
    assert sanitize_display_name(raw) == expected


def test_sql_quoting() -> None:
    assert quote_ident('a"b') == '"a""b"'
    assert quote_literal("it's") == "'it''s'"
    with pytest.raises(ValueError):
        quote_ident("a\x00")


def test_service_token_persisted_and_strong(tmp_path: Path) -> None:
    settings = Settings(home=tmp_path)
    t1 = ensure_service_token(settings)
    t2 = ensure_service_token(settings)
    assert t1 == t2 and len(t1) >= 40
    assert settings.token_path.read_text(encoding="utf-8") == t1

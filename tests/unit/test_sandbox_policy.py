"""P8.3: what the job sandbox grants (pure logic; enforcement is tested in integration)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from axiom_runner import sandbox


def _policy(home: Path, **kw: Any) -> sandbox.Policy:
    args: dict[str, Any] = {
        "home": home,
        "staging": home / "staging" / "job",
        "database_url": None,
        "database_ca_file": None,
        "s3_bucket": "",
        "s3_endpoint": "",
        "s3_ca_file": None,
        "s3_keys": True,
    }
    return sandbox.policy_for(**(args | kw))


def test_local_mode_grants_staging_blobs_and_the_database_only(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "secrets").mkdir(parents=True)
    (home / "metadata.sqlite").write_bytes(b"")
    (home / "metadata.sqlite-wal").write_bytes(b"")
    (home / "secrets" / "model_signing_key").write_text("00", encoding="ascii")
    (home / "secrets" / "service_token").write_text("t", encoding="ascii")
    policy = _policy(home)
    resolved = home.resolve()
    assert policy.write == (
        str((home / "staging" / "job").resolve()),
        str(resolved / "blobs"),
    )
    assert str(resolved / "metadata.sqlite") in policy.write_files
    assert str(resolved / "metadata.sqlite-wal") in policy.write_files
    assert str(resolved / "secrets" / "model_signing_key") in policy.read
    granted = [*policy.read, *policy.write, *policy.write_files]
    assert not any("service_token" in g for g in granted)
    assert str(resolved) not in granted
    assert policy.tcp_ports == ()


def test_directories_containing_the_data_home_are_never_granted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "deploy" / "data"
    home.mkdir(parents=True)
    code = tmp_path / "deploy" / "venv"
    code.mkdir()
    # e.g. a runner started from the deployment directory puts it on sys.path
    monkeypatch.setattr(sys, "path", [str(tmp_path / "deploy"), str(code), ""])
    policy = _policy(home)
    assert str((tmp_path / "deploy").resolve()) in policy.dropped
    assert str((tmp_path / "deploy").resolve()) not in policy.read
    assert str(code.resolve()) in policy.read


@pytest.mark.parametrize(
    ("kw", "ports"),
    [
        ({"database_url": "postgresql://u:p@db.internal:6432/axiom"}, (6432,)),
        ({"database_url": "postgresql://u:p@db.internal/axiom"}, (5432,)),
        ({"s3_bucket": "b"}, (443,)),
        ({"s3_bucket": "b", "s3_keys": False}, (80, 443)),  # role credentials from metadata
        ({"s3_bucket": "b", "s3_endpoint": "https://s3.example.org"}, (443,)),
        ({"s3_bucket": "b", "s3_endpoint": "http://127.0.0.1:58333"}, (58333,)),
        (
            {
                "database_url": "postgresql://u:p@127.0.0.1:55432/axiom",
                "s3_bucket": "b",
                "s3_endpoint": "http://127.0.0.1:58333",
            },
            (55432, 58333),
        ),
    ],
)
def test_network_is_limited_to_the_storage_ports(
    tmp_path: Path, kw: dict[str, Any], ports: tuple[int, ...]
) -> None:
    policy = _policy(tmp_path / "home", **kw)
    assert policy.tcp_ports == ports
    if "database_url" in kw:  # server mode: the SQLite files are not granted
        assert policy.write_files == ("/dev/null",)


def test_capability_matches_the_platform() -> None:
    cap = sandbox.capability()
    if sys.platform == "win32":
        assert cap == "processes"
    elif sys.platform.startswith("linux"):
        assert cap == ("full" if sandbox.landlock_abi() >= sandbox.MIN_ABI else "none")
    else:
        assert cap == "none"

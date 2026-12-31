from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom_api.main import create_app
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.worker import Runner
from tests import server_storage

FIXTURES = Path(__file__).parent / "fixtures"
TOKEN = "test-token-" + "x" * 40
# ADR-025: server mode needs operator-supplied keys and refuses test-marked secrets unless
# told it is a test. Fixed, public test values (sha256 of a label): never use them elsewhere.
SERVER_KEYS: dict[str, Any] = {
    "secrets_key": "v01LcVQdvAwPRrx4s05gujYvPIs1Z6s1MGCcD8a8oYw=",
    "signing_key": "My9yXq8R3D1jHLr769/G+w1o3GR6vSDf60/0ImfQtPw=",
    "allow_test_secrets": True,
    # ADR-026: server-mode tests run jobs inline or on hosts without the production sandbox.
    "allow_unsandboxed_jobs": True,
}


@pytest.fixture(scope="session", autouse=True)
def _server_storage_cleanup() -> Iterator[None]:
    yield
    server_storage.cleanup()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return server_storage.apply(_local_settings(tmp_path))


def _local_settings(tmp_path: Path) -> Settings:
    return Settings(
        home=tmp_path / "axiom_home",
        allowed_hosts=("testserver", "127.0.0.1", "localhost"),
        service_token=TOKEN,
        duckdb_threads=2,
        job_heartbeat_seconds=1,
        job_lease_seconds=5,
        max_upload_bytes=1024 * 1024,
        job_isolation="inline",  # fast path; process isolation has dedicated tests
        # ADR-018: CI gives Linux jobs a delegated cgroup; elsewhere RLIMIT_AS is the fallback.
        job_cgroup_root=os.environ.get("AXIOM_JOB_CGROUP_ROOT") or None,
    )


@pytest.fixture
def state(settings: Settings) -> Iterator[AppState]:
    built = AppState.build(settings)
    yield built
    built.engine.dispose()


@pytest.fixture
def client(settings: Settings, state: AppState) -> Iterator[TestClient]:
    app = create_app(settings, state)
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c


@pytest.fixture
def anon_client(settings: Settings, state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(settings, state)) as c:
        yield c


@pytest.fixture
def runner(state: AppState) -> Runner:
    return Runner(state)


def drain(runner: Runner, max_jobs: int = 10) -> int:
    """Run queued jobs until the queue is empty. Returns jobs executed."""
    n = 0
    while n < max_jobs and runner.run_once() is not None:
        n += 1
    return n


@pytest.fixture
def make_settings(tmp_path: Path):  # type: ignore[no-untyped-def]
    def _make(**kw: object) -> Settings:
        base = Settings(
            home=tmp_path / "axiom_home",
            allowed_hosts=("testserver",),
            service_token=TOKEN,
        )
        return server_storage.apply(replace(base, **kw))  # type: ignore[arg-type]

    return _make

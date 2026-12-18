"""Runtime settings, read from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
MiB = 1024 * 1024


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return default if raw is None or raw == "" else int(raw)


@dataclass(frozen=True)
class Settings:
    home: Path
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost")
    max_upload_bytes: int = 100 * MiB
    preview_default_rows: int = 100
    preview_max_rows: int = 1000
    duckdb_threads: int = 4
    duckdb_memory_limit: str = "2GiB"
    job_lease_seconds: int = 30
    job_heartbeat_seconds: int = 5
    runner_poll_seconds: float = 1.0
    # Job execution hardening (see axiom_runner.isolation for hard vs advisory limits).
    job_isolation: str = "process"  # "process" (isolated, enforced) | "inline" (tests only)
    job_timeout_s: int = 3600
    job_memory_mb: int = 4096
    max_concurrent_jobs: int = 1
    cancel_grace_s: float = 10.0
    runner_handlers: str = "axiom_runner.handlers"
    scheduler_enabled: bool = True  # the runner's local scheduler thread
    scheduler_poll_seconds: float = 15.0
    service_token: str | None = field(default=None, repr=False)

    @property
    def database_path(self) -> Path:
        return self.home / "metadata.sqlite"

    @property
    def token_path(self) -> Path:
        return self.home / "secrets" / "service_token"

    @classmethod
    def from_env(cls) -> Settings:
        home = Path(os.environ.get("AXIOM_HOME") or (Path.cwd() / ".axiom"))
        return cls(
            home=home.resolve(),
            api_host=os.environ.get("AXIOM_API_HOST", "127.0.0.1"),
            api_port=_int("AXIOM_API_PORT", 8000),
            max_upload_bytes=_int("AXIOM_MAX_UPLOAD_BYTES", 100 * MiB),
            duckdb_threads=_int("AXIOM_DUCKDB_THREADS", 4),
            duckdb_memory_limit=os.environ.get("AXIOM_DUCKDB_MEMORY_LIMIT", "2GiB"),
            service_token=os.environ.get("AXIOM_SERVICE_TOKEN") or None,
            job_isolation=os.environ.get("AXIOM_JOB_ISOLATION", "process"),
            job_timeout_s=_int("AXIOM_JOB_TIMEOUT_S", 3600),
            job_memory_mb=_int("AXIOM_JOB_MEMORY_MB", 4096),
            max_concurrent_jobs=_int("AXIOM_MAX_CONCURRENT_JOBS", 1),
            scheduler_enabled=os.environ.get("AXIOM_SCHEDULER", "on") != "off",
        )

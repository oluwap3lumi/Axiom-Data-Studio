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


def _float(name: str, default: float | None) -> float | None:
    raw = os.environ.get(name)
    return float(raw) if raw else default


AI_PROVIDERS = ("off", "anthropic", "stub")
AUTH_MODES = ("local", "oidc")


def _list(name: str) -> tuple[str, ...]:
    return tuple(x.strip().lower() for x in (os.environ.get(name) or "").split(",") if x.strip())


AI_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _choice(name: str, default: str, allowed: tuple[str, ...]) -> str:
    raw = os.environ.get(name) or default
    if raw not in allowed:
        raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
    return raw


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
    # Optional AI copilot: "off" (default), "anthropic", or "stub" (tests; not an AI model).
    ai_provider: str = "off"
    ai_model: str | None = None
    ai_effort: str = "medium"
    ai_fallbacks: bool = True
    ai_max_tokens: int = 200_000  # per conversation, input + output
    ai_max_cost_usd: float = 1.0  # per conversation, estimated
    ai_price_in: float | None = None  # USD per million tokens; default: built-in list price
    ai_price_out: float | None = None
    service_token: str | None = field(default=None, repr=False)
    # P8 server mode. "local": one user on one computer, no sign-in (default). "oidc": users
    # sign in with an OpenID Connect provider and see only the projects they are members of.
    auth_mode: str = "local"
    public_url: str = ""  # e.g. https://axiom.example.org, the address users open
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str | None = field(default=None, repr=False)
    oidc_scopes: str = "openid email profile"
    oidc_allowed_domains: tuple[str, ...] = ()  # verified e-mail domains allowed to sign in
    admin_emails: tuple[str, ...] = ()  # verified e-mails of deployment administrators
    project_creators: str = "everyone"  # "everyone" | "admins"
    session_idle_minutes: int = 60
    session_max_hours: int = 12

    @property
    def server_mode(self) -> bool:
        return self.auth_mode == "oidc"

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")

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
            ai_provider=_choice("AXIOM_AI_PROVIDER", "off", AI_PROVIDERS),
            ai_model=os.environ.get("AXIOM_AI_MODEL") or None,
            ai_effort=_choice("AXIOM_AI_EFFORT", "medium", AI_EFFORTS),
            ai_fallbacks=os.environ.get("AXIOM_AI_FALLBACKS", "on") != "off",
            ai_max_tokens=_int("AXIOM_AI_MAX_TOKENS", 200_000),
            ai_max_cost_usd=_float("AXIOM_AI_MAX_COST_USD", 1.0) or 0.0,
            ai_price_in=_float("AXIOM_AI_PRICE_IN", None),
            ai_price_out=_float("AXIOM_AI_PRICE_OUT", None),
            auth_mode=_choice("AXIOM_AUTH", "local", AUTH_MODES),
            public_url=(os.environ.get("AXIOM_PUBLIC_URL") or "").rstrip("/"),
            oidc_issuer=(os.environ.get("AXIOM_OIDC_ISSUER") or "").rstrip("/"),
            oidc_client_id=os.environ.get("AXIOM_OIDC_CLIENT_ID", ""),
            oidc_client_secret=os.environ.get("AXIOM_OIDC_CLIENT_SECRET") or None,
            oidc_scopes=os.environ.get("AXIOM_OIDC_SCOPES", "openid email profile"),
            oidc_allowed_domains=_list("AXIOM_OIDC_ALLOWED_DOMAINS"),
            admin_emails=_list("AXIOM_ADMIN_EMAILS"),
            project_creators=_choice("AXIOM_PROJECT_CREATORS", "everyone", ("everyone", "admins")),
            session_idle_minutes=_int("AXIOM_SESSION_IDLE_MINUTES", 60),
            session_max_hours=_int("AXIOM_SESSION_MAX_HOURS", 12),
        ).validated()

    def validated(self) -> Settings:
        """Refuse server-mode configurations that would be unsafe or cannot work."""
        if not self.server_mode:
            return self
        missing = [
            n
            for n, v in (
                ("AXIOM_PUBLIC_URL", self.public_url),
                ("AXIOM_OIDC_ISSUER", self.oidc_issuer),
                ("AXIOM_OIDC_CLIENT_ID", self.oidc_client_id),
            )
            if not v
        ]
        if missing:
            raise ValueError(f"AXIOM_AUTH=oidc needs {', '.join(missing)}")
        from urllib.parse import urlsplit  # noqa: PLC0415

        for name, url in (
            ("AXIOM_PUBLIC_URL", self.public_url),
            ("AXIOM_OIDC_ISSUER", self.oidc_issuer),
        ):
            parts = urlsplit(url)
            loopback = parts.hostname in LOOPBACK_HOSTS
            if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
                raise ValueError(f"{name} must use https (http is allowed only on this computer)")
        return self

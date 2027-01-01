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
JOB_SANDBOX_MODES = ("auto", "required", "off")
JOB_CGROUP_MODES = ("auto", "required", "off")
JOB_NETWORK_MODES = ("landlock", "host")
RATE_LIMIT_MODES = ("auto", "on", "off")
ADMIN_PROVISIONING_MODES = ("sign_in", "cli")
BACKUP_ENCRYPTION_MODES = ("auto", "required", "off")
# ADR-028: S3 Object Lock modes for off-site backup copies ("" = no lock requested).
BACKUP_LOCK_MODES = ("", "GOVERNANCE", "COMPLIANCE")
POOL_NAME = r"[a-z0-9][a-z0-9_-]{0,63}"
DATABASE_MIGRATION_MODES = ("startup", "external")
# ADR-024 object storage. "none": no encryption header (the operator accepts the bucket's own
# behaviour); "" (unset) is refused in server mode so the choice is always explicit.
S3_SSE_MODES = ("", "AES256", "aws:kms", "none")
S3_CHECK_MODES = ("auto", "strict")
S3_VERSIONING_MODES = ("off", "required")
# ADR-023: PostgreSQL role names Axiom grants privileges to (lower case, unquoted identifiers).
PG_ROLE_NAME = r"[a-z_][a-z0-9_]{0,62}"


def _check_https_url(name: str, url: str, loopback_http: bool, *, origin: bool = False) -> None:
    """ADR-021: an absolute https URL (an origin only, if ``origin``); never a silent http.

    http is accepted only for a loopback host and only with AXIOM_ALLOW_LOOPBACK_HTTP=1.
    """
    from urllib.parse import urlsplit  # noqa: PLC0415

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid URL") from exc
    if not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError(f"{name} must be an absolute URL with a host and no credentials")
    if parts.query or parts.fragment or "#" in url:
        raise ValueError(f"{name} must not contain a query or a fragment")
    if origin and parts.path not in ("", "/"):
        raise ValueError(f"{name} must be an origin only, e.g. https://axiom.example.org")
    if port == 0:
        raise ValueError(f"{name} has an invalid port")
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS and loopback_http:
        return
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        raise ValueError(
            f"{name} must use https; http on this computer needs AXIOM_ALLOW_LOOPBACK_HTTP=1"
            " (testing only)"
        )
    raise ValueError(f"{name} must use https")


def _check_database_url(name: str, url: str) -> None:
    """ADR-023: a postgresql:// address with a host, without query options (TLS is configured
    by Axiom, never by URL options such as sslmode=disable)."""
    from urllib.parse import urlsplit  # noqa: PLC0415

    if not url.startswith(("postgresql://", "postgresql+pg8000://")):
        raise ValueError(f"{name} must be a postgresql:// address")
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises on an invalid port
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid address") from exc
    if parts.query or parts.fragment:
        raise ValueError(f"{name} must not carry query options; use AXIOM_DATABASE_CA_FILE for TLS")
    if not parts.hostname:
        raise ValueError(f"{name} must name a host (Unix sockets are not supported)")
    if not parts.path.strip("/"):
        raise ValueError(f"{name} must name a database")


def _secret(name: str) -> str | None:
    """``name`` or the file named by ``name_FILE`` (ADR-025, ``secret_sources``)."""
    from axiom_api.secret_sources import read_secret  # noqa: PLC0415

    return read_secret(name)


def _secret_list(name: str) -> tuple[str, ...]:
    raw = _secret(name) or ""
    return tuple(k.strip() for k in raw.replace("\n", ",").split(",") if k.strip())


def _b64_key(name: str, value: str) -> bytes:
    import base64  # noqa: PLC0415
    import binascii  # noqa: PLC0415

    try:
        raw = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{name} is not valid base64") from exc
    if len(raw) != 32:
        raise ValueError(f"{name} must be 32 bytes (base64), not {len(raw)}")
    return raw


def signing_key_id(seed: bytes) -> str:
    """Key id of an Ed25519 seed: sha256 of the raw public key, 16 hex (as ``signing``)."""
    import hashlib  # noqa: PLC0415

    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: PLC0415
        Ed25519PrivateKey,
    )

    public = (
        Ed25519PrivateKey.from_private_bytes(seed)
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    return hashlib.sha256(public).hexdigest()[:16]


def _check_s3_endpoint(name: str, endpoint: str, loopback_http: bool) -> None:
    from urllib.parse import urlsplit  # noqa: PLC0415

    if not endpoint:
        return
    parts = urlsplit(endpoint)
    loopback = parts.hostname in LOOPBACK_HOSTS
    plain_ok = parts.scheme == "http" and loopback and loopback_http
    if parts.scheme != "https" and not plain_ok:
        raise ValueError(
            f"{name} must use https (http only on this computer with "
            "AXIOM_S3_ALLOW_LOOPBACK_HTTP=1, for tests)"
        )
    if parts.path not in ("", "/") or parts.query or parts.username:
        raise ValueError(f"{name} must be a bare https://host[:port] address")


def _choice(name: str, default: str, allowed: tuple[str, ...]) -> str:
    raw = os.environ.get(name) or default
    if raw not in allowed:
        raise ValueError(f"{name} must be one of: {', '.join(allowed)}")
    return raw


S3_TARGET_FIELDS = (
    "bucket",
    "prefix",
    "endpoint",
    "region",
    "access_key_id",
    "secret_access_key",
    "ca_file",
    "sse",
    "kms_key_id",
    "lock_mode",
    "lock_days",
)


@dataclass(frozen=True)
class S3Target:
    """A separate, write-once S3 destination: off-site backups (ADR-028) or the external
    audit trail (ADR-029). ``env`` is the variable prefix, e.g. ``AXIOM_AUDIT_S3``."""

    env: str
    bucket: str
    prefix: str
    endpoint: str
    region: str
    access_key_id: str | None = field(repr=False)
    secret_access_key: str | None = field(repr=False)
    ca_file: str | None
    sse: str
    kms_key_id: str
    lock_mode: str
    lock_days: int


def _s3_target_env(kind: str) -> dict[str, object]:
    """``AXIOM_<KIND>_S3_*`` -> Settings fields ``<kind>_s3_*``."""
    env = f"AXIOM_{kind.upper()}_S3_"
    f = f"{kind}_s3_"
    return {
        f + "bucket": os.environ.get(env + "BUCKET", ""),
        f + "prefix": os.environ.get(env + "PREFIX", ""),
        f + "endpoint": (os.environ.get(env + "ENDPOINT") or "").rstrip("/"),
        f + "region": os.environ.get(env + "REGION", ""),
        f + "access_key_id": _secret(env + "ACCESS_KEY_ID"),
        f + "secret_access_key": _secret(env + "SECRET_ACCESS_KEY"),
        f + "ca_file": os.environ.get(env + "CA_FILE") or None,
        f + "sse": _choice(env + "SSE", "", S3_SSE_MODES),
        f + "kms_key_id": os.environ.get(env + "KMS_KEY_ID", ""),
        f + "lock_mode": _choice(env + "LOCK_MODE", "", BACKUP_LOCK_MODES),
        f + "lock_days": _int(env + "LOCK_DAYS", 0),
    }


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
    # P8.3 OS sandbox of job processes (see axiom_runner.sandbox): "auto" applies what this
    # computer supports and records it; "required" refuses to run jobs without the full
    # sandbox (Linux with Landlock); "off" applies none (the project scope still applies).
    job_sandbox: str = "auto"
    # ADR-018 per-job memory limit with Linux cgroup v2 (see axiom_runner.cgroups): "auto"
    # uses a delegated cgroup when there is one and otherwise falls back to RLIMIT_AS;
    # "required" refuses to start the runner without one; "off" always uses RLIMIT_AS.
    job_cgroup: str = "auto"
    job_cgroup_root: str | None = None  # explicit delegated cgroup for job cgroups
    # P8.3 worker pool this runner serves; each project belongs to one pool.
    worker_pool: str = "default"
    # ADR-026 job limits beyond memory and time (see axiom_runner.cgroups and the runner guide).
    job_max_tasks: int = 128  # pids.max of each job cgroup: threads and processes together
    job_cpus: float = 0.0  # cpu.max of each job cgroup in CPUs; 0 = duckdb_threads
    job_disk_mb: int = 10240  # bytes a job may keep in its staging directory (and per file)
    max_jobs_per_project: int = 0  # running jobs per project in this pool; 0 = slots - 1 (min 1)
    # Outgoing connections of jobs: "landlock" needs Landlock ABI 4 (kernel 6.7+) in server
    # mode; "host" states that a host firewall restricts the pool user's traffic instead.
    job_network: str = "landlock"
    # Tests only: server mode otherwise requires sandboxed, cgroup-limited job processes.
    allow_unsandboxed_jobs: bool = False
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
    # Server mode needs https addresses. "1" also accepts http://127.0.0.1 / localhost
    # addresses, for testing on one computer only (ADR-021); never set it on a server.
    allow_loopback_http: bool = False
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str | None = field(default=None, repr=False)
    oidc_scopes: str = "openid email profile"
    oidc_allowed_domains: tuple[str, ...] = ()  # verified e-mail domains allowed to sign in
    admin_emails: tuple[str, ...] = ()  # verified e-mails of deployment administrators
    # ADR-022: how an address on admin_emails becomes an administrator. "sign_in": the first
    # identity that signs in with it verified is granted (and bound to it); "cli": only
    # `axiom-admin admin-grant`. Either way the address must stay listed and verified.
    admin_provisioning: str = "sign_in"
    # ADR-022: send people to the provider's end_session_endpoint after signing out of Axiom
    # ("auto": when the provider publishes one; "off": sign out of Axiom only).
    oidc_provider_logout: str = "auto"
    project_creators: str = "everyone"  # "everyone" | "admins"
    session_idle_minutes: int = 60
    session_max_hours: int = 12
    # P8.2 shared storage for server deployments. Unset: SQLite and blobs under ``home``.
    # PostgreSQL metadata (postgresql://user:password@host:port/db); TLS with certificate
    # verification is required unless the host is this computer.
    database_url: str | None = field(default=None, repr=False)
    database_ca_file: str | None = None
    # ADR-023 PostgreSQL hardening. Plaintext only to a database on this computer, and only
    # when explicitly allowed; every other connection is TLS with full certificate checks.
    database_allow_loopback_plaintext: bool = False
    # "startup": the API and runner migrate the schema when they start (one role owns the
    # tables). "external": they never run DDL; `axiom-migrate` does, with the owner role in
    # AXIOM_DATABASE_MIGRATION_URL, and they refuse to start on an older schema or with a
    # role that owns tables or may create objects.
    database_migrations: str = "startup"
    database_migration_url: str | None = field(default=None, repr=False)
    # Roles `axiom-migrate` grants table privileges to after each upgrade (empty: none).
    database_app_role: str = ""
    database_worker_role: str = ""
    # Connection pool, per process. Job processes use a pool of their own of at most 2.
    database_pool_size: int = 5
    database_max_overflow: int = 5
    database_pool_timeout_s: int = 30  # wait for a free pooled connection, then 503
    database_pool_recycle_s: int = 1800  # replace connections older than this
    database_timeout_s: int = 30  # connect and socket timeout
    database_statement_timeout_s: int = 25  # server-side; 0 = off
    database_idle_transaction_timeout_s: int = 0  # idle_in_transaction_session_timeout; 0 = off
    # S3-compatible object storage for artifact content; ``home`` then keeps only a verified
    # local cache, staging space and secrets.
    s3_bucket: str = ""
    s3_prefix: str = ""  # key prefix inside the bucket, e.g. "axiom/"
    s3_endpoint: str = ""  # empty: AWS S3; otherwise e.g. https://storage.example.org
    s3_region: str = ""
    s3_access_key_id: str | None = field(default=None, repr=False)
    s3_secret_access_key: str | None = field(default=None, repr=False)
    s3_ca_file: str | None = None
    # Server-side encryption requested on every upload and checked afterwards: "AES256"
    # (SSE-S3), "aws:kms" (SSE-KMS, with s3_kms_key_id) or "none"; unset is refused in server
    # mode (ADR-024). Existing objects stored without it are uploaded again, encrypted.
    s3_sse: str = ""
    s3_kms_key_id: str = ""
    # ADR-024: http only to this computer and only with AXIOM_S3_ALLOW_LOOPBACK_HTTP=1 (tests).
    s3_allow_loopback_http: bool = False
    # Bucket checks at start-up. "auto": refuse a bucket shown to be public or wrongly set up,
    # warn about what the provider cannot report; "strict": also refuse anything unverified.
    s3_checks: str = "auto"
    s3_versioning: str = "off"  # "required": refuse to start unless bucket versioning is on
    # Unreferenced objects younger than this are never deleted; content older than half of it
    # is uploaded again when reused, so a live upload is never mistaken for an orphan.
    s3_orphan_grace_days: int = 30
    # P8.4 connectors. Secrets (passwords, tokens) are encrypted with this key (32 bytes,
    # base64); unset: a key file under home/secrets is created on first use.
    secrets_key: str | None = field(default=None, repr=False)
    # Server mode: connectors reach only public addresses unless the host, address or network
    # is listed here (comma-separated, e.g. "db.internal,10.20.0.0/16").
    connector_allowed_hosts: tuple[str, ...] = ()
    connector_ca_file: str | None = None  # extra trusted CAs (PEM) for connector TLS
    connector_timeout_s: int = 60  # connect, statement and request timeout
    connector_max_rows: int = 5_000_000  # per load
    connector_max_bytes: int = 1024 * MiB  # per load (REST: response bytes)
    # P8.5 observability. Log format "auto": JSON in server mode, text otherwise.
    log_format: str = "auto"
    log_level: str = "INFO"
    # Bearer token for /api/v1/metrics; unset: the endpoint does not exist (404).
    metrics_token: str | None = field(default=None, repr=False)
    # ADR-027: statements at least this slow are counted and logged (type and time only);
    # 0 turns the log line off. Readiness checks taking longer than ready_timeout_s fail.
    db_slow_query_ms: int = 1000
    ready_timeout_s: float = 5.0
    # ADR-019 rate limits: "auto" = on in server mode, off in local mode (one user).
    # ADR-020 encrypted backups: the recipient's X25519 public key (base64). "auto" encrypts
    # when a recipient is set; "required" refuses to write an unencrypted backup.
    backup_recipient: str | None = None
    backup_encryption: str = "auto"
    # ADR-028. Plaintext staging (the metadata snapshot, the signed zip before encryption, a
    # decrypted copy during verify) happens in a private directory under this one, never next
    # to the archive; unset: the system temporary directory.
    backup_work_dir: str | None = None
    # Off-site copies (axiom-admin backup-push, backup --push): a separate bucket, ideally in
    # another region or with another provider, with credentials that cannot delete, and S3
    # Object Lock (mode + days) so a copy cannot be removed before its retention ends.
    backup_s3_bucket: str = ""
    backup_s3_prefix: str = ""
    backup_s3_endpoint: str = ""
    backup_s3_region: str = ""
    backup_s3_access_key_id: str | None = field(default=None, repr=False)
    backup_s3_secret_access_key: str | None = field(default=None, repr=False)
    backup_s3_ca_file: str | None = None
    backup_s3_sse: str = ""
    backup_s3_kms_key_id: str = ""
    backup_s3_lock_mode: str = ""
    backup_s3_lock_days: int = 0
    # ADR-029 audit trail. Checkpoints are signed with a key of their own (32-byte Ed25519 seed,
    # base64) that only the host running `axiom-admin audit-checkpoint` holds, never the API or
    # runners; verifiers trust its public key (and earlier ones) through audit_trusted_keys.
    audit_signing_key: str | None = field(default=None, repr=False)
    audit_trusted_keys: tuple[str, ...] = ()
    # External append-only destination for checkpoints and event segments (S3 Object Lock).
    audit_s3_bucket: str = ""
    audit_s3_prefix: str = ""
    audit_s3_endpoint: str = ""
    audit_s3_region: str = ""
    audit_s3_access_key_id: str | None = field(default=None, repr=False)
    audit_s3_secret_access_key: str | None = field(default=None, repr=False)
    audit_s3_ca_file: str | None = None
    audit_s3_sse: str = ""
    audit_s3_kms_key_id: str = ""
    audit_s3_lock_mode: str = ""
    audit_s3_lock_days: int = 0
    # Days audit events stay in the database before `audit-purge` may remove them (only events
    # already covered by an externally stored checkpoint). 0: keep them forever.
    audit_retention_days: int = 0
    rate_limit: str = "auto"
    rate_limit_reads_per_minute: int = 600
    rate_limit_writes_per_minute: int = 120
    rate_limit_signin_per_minute: int = 20
    signin_lockout_failures: int = 10
    signin_lockout_minutes: int = 15
    # P8.5 signatures: Ed25519 private key (32-byte seed, base64); unset: a key file under
    # home/secrets is created on first use. Earlier public keys still accepted when verifying.
    signing_key: str | None = field(default=None, repr=False)
    signing_trusted_keys: tuple[str, ...] = ()
    # ADR-025 key lifecycle. Earlier connector-secret keys (decrypt only, until
    # axiom-admin secrets-rekey has moved every secret to secrets_key); key ids (16 hex) of
    # signing keys whose signatures must no longer be trusted; the X25519 public key that key
    # escrow archives are encrypted for (must differ from backup_recipient).
    secrets_previous_keys: tuple[str, ...] = field(default=(), repr=False)
    signing_revoked_keys: tuple[str, ...] = ()
    key_escrow_recipient: str | None = None
    # Tests only: server mode otherwise refuses secrets marked as test or placeholder values.
    allow_test_secrets: bool = False

    @property
    def server_mode(self) -> bool:
        return self.auth_mode == "oidc"

    @property
    def log_json(self) -> bool:
        return self.log_format == "json" or (self.log_format == "auto" and self.server_mode)

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")

    @property
    def object_store(self) -> bool:
        return bool(self.s3_bucket)

    @property
    def backup_offsite(self) -> bool:
        return bool(self.backup_s3_bucket)

    @property
    def audit_external(self) -> bool:
        return bool(self.audit_s3_bucket)

    def s3_target(self, kind: str) -> S3Target:
        """``backup`` or ``audit``: that destination's settings."""
        return S3Target(
            f"AXIOM_{kind.upper()}_S3",
            *(getattr(self, f"{kind}_s3_{name}") for name in S3_TARGET_FIELDS),
        )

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
            service_token=_secret("AXIOM_SERVICE_TOKEN"),
            job_isolation=os.environ.get("AXIOM_JOB_ISOLATION", "process"),
            job_timeout_s=_int("AXIOM_JOB_TIMEOUT_S", 3600),
            job_memory_mb=_int("AXIOM_JOB_MEMORY_MB", 4096),
            max_concurrent_jobs=_int("AXIOM_MAX_CONCURRENT_JOBS", 1),
            job_sandbox=_choice("AXIOM_JOB_SANDBOX", "auto", JOB_SANDBOX_MODES),
            job_cgroup=_choice("AXIOM_JOB_CGROUP", "auto", JOB_CGROUP_MODES),
            job_cgroup_root=os.environ.get("AXIOM_JOB_CGROUP_ROOT") or None,
            worker_pool=os.environ.get("AXIOM_WORKER_POOL") or "default",
            job_max_tasks=_int("AXIOM_JOB_MAX_TASKS", 128),
            job_cpus=_float("AXIOM_JOB_CPUS", 0.0) or 0.0,
            job_disk_mb=_int("AXIOM_JOB_DISK_MB", 10240),
            max_jobs_per_project=_int("AXIOM_MAX_JOBS_PER_PROJECT", 0),
            job_network=_choice("AXIOM_JOB_NETWORK", "landlock", JOB_NETWORK_MODES),
            allow_unsandboxed_jobs=os.environ.get("AXIOM_ALLOW_UNSANDBOXED_JOBS", "") == "1",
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
            allow_loopback_http=os.environ.get("AXIOM_ALLOW_LOOPBACK_HTTP", "") == "1",
            oidc_issuer=(os.environ.get("AXIOM_OIDC_ISSUER") or "").rstrip("/"),
            oidc_client_id=os.environ.get("AXIOM_OIDC_CLIENT_ID", ""),
            oidc_client_secret=_secret("AXIOM_OIDC_CLIENT_SECRET"),
            oidc_scopes=os.environ.get("AXIOM_OIDC_SCOPES", "openid email profile"),
            oidc_allowed_domains=_list("AXIOM_OIDC_ALLOWED_DOMAINS"),
            admin_emails=_list("AXIOM_ADMIN_EMAILS"),
            admin_provisioning=_choice(
                "AXIOM_ADMIN_PROVISIONING", "sign_in", ADMIN_PROVISIONING_MODES
            ),
            oidc_provider_logout=_choice("AXIOM_OIDC_PROVIDER_LOGOUT", "auto", ("auto", "off")),
            project_creators=_choice("AXIOM_PROJECT_CREATORS", "everyone", ("everyone", "admins")),
            session_idle_minutes=_int("AXIOM_SESSION_IDLE_MINUTES", 60),
            session_max_hours=_int("AXIOM_SESSION_MAX_HOURS", 12),
            database_url=_secret("AXIOM_DATABASE_URL"),
            database_ca_file=os.environ.get("AXIOM_DATABASE_CA_FILE") or None,
            database_allow_loopback_plaintext=(
                os.environ.get("AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT", "") == "1"
            ),
            database_migrations=_choice(
                "AXIOM_DATABASE_MIGRATIONS", "startup", DATABASE_MIGRATION_MODES
            ),
            database_migration_url=_secret("AXIOM_DATABASE_MIGRATION_URL"),
            database_app_role=os.environ.get("AXIOM_DATABASE_APP_ROLE", ""),
            database_worker_role=os.environ.get("AXIOM_DATABASE_WORKER_ROLE", ""),
            database_pool_size=_int("AXIOM_DATABASE_POOL_SIZE", 5),
            database_max_overflow=_int("AXIOM_DATABASE_MAX_OVERFLOW", 5),
            database_pool_timeout_s=_int("AXIOM_DATABASE_POOL_TIMEOUT_S", 30),
            database_pool_recycle_s=_int("AXIOM_DATABASE_POOL_RECYCLE_S", 1800),
            database_timeout_s=_int("AXIOM_DATABASE_TIMEOUT_S", 30),
            database_statement_timeout_s=_int("AXIOM_DATABASE_STATEMENT_TIMEOUT_S", 25),
            database_idle_transaction_timeout_s=_int(
                "AXIOM_DATABASE_IDLE_TRANSACTION_TIMEOUT_S", 0
            ),
            s3_bucket=os.environ.get("AXIOM_S3_BUCKET", ""),
            s3_prefix=os.environ.get("AXIOM_S3_PREFIX", ""),
            s3_endpoint=(os.environ.get("AXIOM_S3_ENDPOINT") or "").rstrip("/"),
            s3_region=os.environ.get("AXIOM_S3_REGION", ""),
            s3_access_key_id=_secret("AXIOM_S3_ACCESS_KEY_ID"),
            s3_secret_access_key=_secret("AXIOM_S3_SECRET_ACCESS_KEY"),
            s3_ca_file=os.environ.get("AXIOM_S3_CA_FILE") or None,
            s3_sse=_choice("AXIOM_S3_SSE", "", S3_SSE_MODES),
            s3_kms_key_id=os.environ.get("AXIOM_S3_KMS_KEY_ID", ""),
            s3_allow_loopback_http=os.environ.get("AXIOM_S3_ALLOW_LOOPBACK_HTTP", "") == "1",
            s3_checks=_choice("AXIOM_S3_CHECKS", "auto", S3_CHECK_MODES),
            s3_versioning=_choice("AXIOM_S3_VERSIONING", "off", S3_VERSIONING_MODES),
            s3_orphan_grace_days=_int("AXIOM_S3_ORPHAN_GRACE_DAYS", 30),
            secrets_key=_secret("AXIOM_SECRETS_KEY"),
            connector_allowed_hosts=_list("AXIOM_CONNECTOR_ALLOWED_HOSTS"),
            connector_ca_file=os.environ.get("AXIOM_CONNECTOR_CA_FILE") or None,
            connector_timeout_s=_int("AXIOM_CONNECTOR_TIMEOUT_S", 60),
            connector_max_rows=_int("AXIOM_CONNECTOR_MAX_ROWS", 5_000_000),
            connector_max_bytes=_int("AXIOM_CONNECTOR_MAX_BYTES", 1024 * MiB),
            log_format=_choice("AXIOM_LOG_FORMAT", "auto", ("auto", "json", "text")),
            log_level=_choice("AXIOM_LOG_LEVEL", "INFO", ("DEBUG", "INFO", "WARNING", "ERROR")),
            metrics_token=_secret("AXIOM_METRICS_TOKEN"),
            db_slow_query_ms=_int("AXIOM_DB_SLOW_QUERY_MS", 1000),
            ready_timeout_s=_float("AXIOM_READY_TIMEOUT_S", 5.0) or 5.0,
            backup_recipient=os.environ.get("AXIOM_BACKUP_RECIPIENT") or None,
            backup_encryption=_choice("AXIOM_BACKUP_ENCRYPTION", "auto", BACKUP_ENCRYPTION_MODES),
            backup_work_dir=os.environ.get("AXIOM_BACKUP_WORK_DIR") or None,
            **_s3_target_env("backup"),  # type: ignore[arg-type]
            **_s3_target_env("audit"),  # type: ignore[arg-type]
            audit_signing_key=_secret("AXIOM_AUDIT_SIGNING_KEY"),
            audit_trusted_keys=tuple(
                k.strip()
                for k in os.environ.get("AXIOM_AUDIT_TRUSTED_KEYS", "").split(",")
                if k.strip()
            ),
            audit_retention_days=_int("AXIOM_AUDIT_RETENTION_DAYS", 0),
            rate_limit=_choice("AXIOM_RATE_LIMIT", "auto", RATE_LIMIT_MODES),
            rate_limit_reads_per_minute=_int("AXIOM_RATE_LIMIT_READS_PER_MINUTE", 600),
            rate_limit_writes_per_minute=_int("AXIOM_RATE_LIMIT_WRITES_PER_MINUTE", 120),
            rate_limit_signin_per_minute=_int("AXIOM_RATE_LIMIT_SIGNIN_PER_MINUTE", 20),
            signin_lockout_failures=_int("AXIOM_SIGNIN_LOCKOUT_FAILURES", 10),
            signin_lockout_minutes=_int("AXIOM_SIGNIN_LOCKOUT_MINUTES", 15),
            signing_key=_secret("AXIOM_SIGNING_KEY"),
            # Base64 is case-sensitive: not parsed with _list (which lowercases).
            signing_trusted_keys=tuple(
                k.strip()
                for k in os.environ.get("AXIOM_SIGNING_TRUSTED_KEYS", "").split(",")
                if k.strip()
            ),
            secrets_previous_keys=_secret_list("AXIOM_SECRETS_PREVIOUS_KEYS"),
            signing_revoked_keys=_list("AXIOM_SIGNING_REVOKED_KEYS"),
            key_escrow_recipient=os.environ.get("AXIOM_KEY_ESCROW_RECIPIENT") or None,
            allow_test_secrets=os.environ.get("AXIOM_ALLOW_TEST_SECRETS", "") == "1",
        ).validated()

    def validated(self) -> Settings:
        """Refuse configurations that would be unsafe or cannot work."""
        self._validate_storage()
        self._validate_target(self.s3_target("backup"))
        self._validate_target(self.s3_target("audit"))
        self._validate_audit()
        self._validate_keys()
        import re  # noqa: PLC0415

        if not re.fullmatch(POOL_NAME, self.worker_pool):
            raise ValueError("AXIOM_WORKER_POOL must be 1-64 of a-z, 0-9, '_' or '-'")
        if self.job_sandbox == "required" and self.job_isolation != "process":
            raise ValueError("AXIOM_JOB_SANDBOX=required needs AXIOM_JOB_ISOLATION=process")
        if self.job_cgroup == "required" and self.job_isolation != "process":
            raise ValueError("AXIOM_JOB_CGROUP=required needs AXIOM_JOB_ISOLATION=process")
        if self.job_cgroup not in JOB_CGROUP_MODES:
            raise ValueError(f"AXIOM_JOB_CGROUP must be one of: {', '.join(JOB_CGROUP_MODES)}")
        self._validate_job_limits()
        if self.backup_encryption not in BACKUP_ENCRYPTION_MODES:
            raise ValueError(
                f"AXIOM_BACKUP_ENCRYPTION must be one of: {', '.join(BACKUP_ENCRYPTION_MODES)}"
            )
        if self.rate_limit not in RATE_LIMIT_MODES:
            raise ValueError(f"AXIOM_RATE_LIMIT must be one of: {', '.join(RATE_LIMIT_MODES)}")
        for name, value in (
            ("AXIOM_RATE_LIMIT_READS_PER_MINUTE", self.rate_limit_reads_per_minute),
            ("AXIOM_RATE_LIMIT_WRITES_PER_MINUTE", self.rate_limit_writes_per_minute),
            ("AXIOM_RATE_LIMIT_SIGNIN_PER_MINUTE", self.rate_limit_signin_per_minute),
            ("AXIOM_SIGNIN_LOCKOUT_MINUTES", self.signin_lockout_minutes),
        ):
            if value < 1:
                raise ValueError(f"{name} must be at least 1")
        if self.signin_lockout_failures < 0:
            raise ValueError("AXIOM_SIGNIN_LOCKOUT_FAILURES must be 0 (off) or more")
        if self.metrics_token is not None and len(self.metrics_token) < 32:
            raise ValueError("AXIOM_METRICS_TOKEN must be at least 32 characters")
        if self.db_slow_query_ms < 0:
            raise ValueError("AXIOM_DB_SLOW_QUERY_MS must be 0 (off) or more")
        if not 0.5 <= self.ready_timeout_s <= 60:
            raise ValueError("AXIOM_READY_TIMEOUT_S must be between 0.5 and 60")
        if not self.server_mode:
            return self
        if self.object_store and not self.s3_sse:
            raise ValueError(
                "Server mode with object storage needs AXIOM_S3_SSE: AES256 (SSE-S3), aws:kms "
                "(SSE-KMS) or none (only if the provider encrypts by other means)"
            )
        if self.backup_offsite and not self.backup_s3_sse:
            raise ValueError(
                "Server mode with an off-site backup bucket needs AXIOM_BACKUP_S3_SSE: AES256, "
                "aws:kms or none (archives are encrypted by Axiom either way)"
            )
        if self.audit_external and not (self.audit_s3_sse and self.audit_s3_lock_mode):
            raise ValueError(
                "Server mode with an external audit bucket needs AXIOM_AUDIT_S3_SSE and "
                "AXIOM_AUDIT_S3_LOCK_MODE + AXIOM_AUDIT_S3_LOCK_DAYS: the copy must be "
                "immutable to be evidence"
            )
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
        if self.admin_provisioning not in ADMIN_PROVISIONING_MODES:
            raise ValueError("AXIOM_ADMIN_PROVISIONING must be sign_in or cli")
        if self.oidc_provider_logout not in ("auto", "off"):
            raise ValueError("AXIOM_OIDC_PROVIDER_LOGOUT must be auto or off")
        for address in self.admin_emails:
            if address.count("@") != 1 or not all(address.split("@")):
                raise ValueError("AXIOM_ADMIN_EMAILS must be full e-mail addresses")
        for domain in self.oidc_allowed_domains:
            if "@" in domain or not domain or domain.startswith(".") or "." not in domain:
                raise ValueError(
                    "AXIOM_OIDC_ALLOWED_DOMAINS must be domain names, e.g. example.org"
                )
        _check_https_url("AXIOM_PUBLIC_URL", self.public_url, self.allow_loopback_http, origin=True)
        _check_https_url("AXIOM_OIDC_ISSUER", self.oidc_issuer, self.allow_loopback_http)
        self._validate_production_jobs()
        self._validate_production_secrets()
        return self

    def _validate_job_limits(self) -> None:
        """ADR-026: per-job limits must be usable values."""
        if self.job_network not in JOB_NETWORK_MODES:
            raise ValueError(f"AXIOM_JOB_NETWORK must be one of: {', '.join(JOB_NETWORK_MODES)}")
        for name, value, low in (
            ("AXIOM_JOB_MAX_TASKS", self.job_max_tasks, 16),
            ("AXIOM_JOB_DISK_MB", self.job_disk_mb, 64),
            ("AXIOM_MAX_JOBS_PER_PROJECT", self.max_jobs_per_project, 0),
            ("AXIOM_MAX_CONCURRENT_JOBS", self.max_concurrent_jobs, 1),
        ):
            if value < low:
                raise ValueError(f"{name} must be at least {low}")
        if self.job_cpus < 0 or self.job_cpus > 1024:
            raise ValueError("AXIOM_JOB_CPUS must be between 0 (= AXIOM_DUCKDB_THREADS) and 1024")

    def _validate_production_jobs(self) -> None:
        """ADR-026: in server mode, jobs run only in sandboxed, cgroup-limited processes."""
        if self.allow_unsandboxed_jobs:
            return
        wrong = [
            f"{name}={want}"
            for name, have, want in (
                ("AXIOM_JOB_ISOLATION", self.job_isolation, "process"),
                ("AXIOM_JOB_SANDBOX", self.job_sandbox, "required"),
                ("AXIOM_JOB_CGROUP", self.job_cgroup, "required"),
            )
            if have != want
        ]
        if wrong:
            raise ValueError(
                f"Server mode needs {', '.join(wrong)}: jobs must not run without the sandbox "
                "and resource limits (docs/deployment/runner.md)"
            )

    @property
    def effective_job_cpus(self) -> float:
        return self.job_cpus or float(max(1, self.duckdb_threads))

    @property
    def effective_max_jobs_per_project(self) -> int:
        return self.max_jobs_per_project or max(1, self.max_concurrent_jobs - 1)

    def _validate_database(self) -> None:
        """ADR-023: PostgreSQL addresses, TLS, roles, migrations and pool bounds."""
        import re  # noqa: PLC0415

        for name, url in (
            ("AXIOM_DATABASE_URL", self.database_url),
            ("AXIOM_DATABASE_MIGRATION_URL", self.database_migration_url),
        ):
            if url is not None:
                _check_database_url(name, url)
        if self.database_migrations not in DATABASE_MIGRATION_MODES:
            raise ValueError("AXIOM_DATABASE_MIGRATIONS must be startup or external")
        if self.database_url is None and (
            self.database_migrations == "external" or self.database_migration_url
        ):
            raise ValueError(
                "AXIOM_DATABASE_MIGRATIONS=external and AXIOM_DATABASE_MIGRATION_URL "
                "need AXIOM_DATABASE_URL (PostgreSQL)"
            )
        roles = [r for r in (self.database_app_role, self.database_worker_role) if r]
        for role in roles:
            if not re.fullmatch(PG_ROLE_NAME, role) or role.startswith("pg_"):
                raise ValueError(
                    "AXIOM_DATABASE_APP_ROLE and AXIOM_DATABASE_WORKER_ROLE must be lower-case "
                    "role names (a-z, 0-9, '_'), not pg_*"
                )
        if len(roles) == 2 and roles[0] == roles[1]:
            raise ValueError("AXIOM_DATABASE_APP_ROLE and AXIOM_DATABASE_WORKER_ROLE must differ")
        for name, value, low in (
            ("AXIOM_DATABASE_POOL_SIZE", self.database_pool_size, 1),
            ("AXIOM_DATABASE_MAX_OVERFLOW", self.database_max_overflow, 0),
            ("AXIOM_DATABASE_POOL_TIMEOUT_S", self.database_pool_timeout_s, 1),
            ("AXIOM_DATABASE_POOL_RECYCLE_S", self.database_pool_recycle_s, 60),
            ("AXIOM_DATABASE_TIMEOUT_S", self.database_timeout_s, 1),
            ("AXIOM_DATABASE_STATEMENT_TIMEOUT_S", self.database_statement_timeout_s, 0),
            (
                "AXIOM_DATABASE_IDLE_TRANSACTION_TIMEOUT_S",
                self.database_idle_transaction_timeout_s,
                0,
            ),
        ):
            if value < low:
                raise ValueError(f"{name} must be at least {low}")
        if self.database_pool_size + self.database_max_overflow > 200:
            raise ValueError(
                "AXIOM_DATABASE_POOL_SIZE + AXIOM_DATABASE_MAX_OVERFLOW must be at most 200"
            )
        if self.database_statement_timeout_s and (
            self.database_statement_timeout_s >= self.database_timeout_s
        ):
            # The server must cancel a slow statement before the client socket gives up, or
            # the statement keeps running (and holding locks) after the client has gone.
            raise ValueError(
                "AXIOM_DATABASE_STATEMENT_TIMEOUT_S must be less than AXIOM_DATABASE_TIMEOUT_S"
            )

    def _validate_keys(self) -> None:
        """ADR-025: malformed keys stop start-up instead of failing at first use."""
        import re  # noqa: PLC0415

        current = _b64_key("AXIOM_SECRETS_KEY", self.secrets_key) if self.secrets_key else None
        seen = {current} if current else set()
        for i, text in enumerate(self.secrets_previous_keys, 1):
            raw = _b64_key(f"AXIOM_SECRETS_PREVIOUS_KEYS entry {i}", text)
            if raw in seen:
                raise ValueError(
                    f"AXIOM_SECRETS_PREVIOUS_KEYS entry {i} repeats the current or an earlier key"
                )
            seen.add(raw)
        if self.secrets_previous_keys and not self.secrets_key:
            raise ValueError(
                "AXIOM_SECRETS_PREVIOUS_KEYS needs AXIOM_SECRETS_KEY (the current key)"
            )
        for kid in self.signing_revoked_keys:
            if not re.fullmatch(r"[0-9a-f]{16}", kid):
                raise ValueError("AXIOM_SIGNING_REVOKED_KEYS holds 16-hex-digit key ids")
        if self.signing_key:
            seed = _b64_key("AXIOM_SIGNING_KEY", self.signing_key)
            if signing_key_id(seed) in self.signing_revoked_keys:
                raise ValueError("AXIOM_SIGNING_KEY is listed in AXIOM_SIGNING_REVOKED_KEYS")
        for name, value in (
            ("AXIOM_BACKUP_RECIPIENT", self.backup_recipient),
            ("AXIOM_KEY_ESCROW_RECIPIENT", self.key_escrow_recipient),
        ):
            if value:
                _b64_key(name, value)
        if (
            self.key_escrow_recipient
            and self.backup_recipient
            and self.key_escrow_recipient.strip() == self.backup_recipient.strip()
        ):
            raise ValueError(
                "AXIOM_KEY_ESCROW_RECIPIENT must differ from AXIOM_BACKUP_RECIPIENT: whoever "
                "holds the backup key must not also get the deployment's keys"
            )

    def _validate_production_secrets(self) -> None:
        """ADR-025, server mode: keys come from the operator, never generated next to the
        data, and no test or placeholder value is used."""
        missing = [
            name
            for name, value in (
                ("AXIOM_SECRETS_KEY", self.secrets_key),
                ("AXIOM_SIGNING_KEY", self.signing_key),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                f"Server mode needs {' and '.join(missing)} (or the _FILE form) from your "
                "secret manager: keys generated inside AXIOM_HOME sit next to the data they "
                "protect. Create them with `axiom-admin keygen` (docs/deployment/secrets.md)"
            )
        if self.allow_test_secrets:
            return
        from urllib.parse import urlsplit  # noqa: PLC0415

        from axiom_api.secret_sources import looks_like_test_value  # noqa: PLC0415

        values = {
            "AXIOM_SERVICE_TOKEN": self.service_token,
            "AXIOM_OIDC_CLIENT_SECRET": self.oidc_client_secret,
            "AXIOM_S3_SECRET_ACCESS_KEY": self.s3_secret_access_key,
            "AXIOM_BACKUP_S3_SECRET_ACCESS_KEY": self.backup_s3_secret_access_key,
            "AXIOM_AUDIT_S3_SECRET_ACCESS_KEY": self.audit_s3_secret_access_key,
            "AXIOM_METRICS_TOKEN": self.metrics_token,
        }
        for name, url in (
            ("AXIOM_DATABASE_URL", self.database_url),
            ("AXIOM_DATABASE_MIGRATION_URL", self.database_migration_url),
        ):
            values[name] = urlsplit(url).password if url else None
        marked = [name for name, value in values.items() if looks_like_test_value(value)]
        if marked:
            raise ValueError(
                f"{', '.join(marked)} hold a test or placeholder value; set real secrets "
                "(AXIOM_ALLOW_TEST_SECRETS=1 is for the test suites only)"
            )

    def _validate_storage(self) -> None:
        import re  # noqa: PLC0415

        self._validate_database()
        if not self.s3_bucket:
            if self.s3_endpoint or self.s3_prefix:
                raise ValueError("AXIOM_S3_ENDPOINT and AXIOM_S3_PREFIX need AXIOM_S3_BUCKET")
            return
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", self.s3_bucket):
            raise ValueError("AXIOM_S3_BUCKET is not a valid bucket name")
        if self.s3_prefix and not re.fullmatch(r"([A-Za-z0-9_-]+/)+", self.s3_prefix):
            raise ValueError("AXIOM_S3_PREFIX must look like 'name/' or 'a/b/'")
        _check_s3_endpoint("AXIOM_S3_ENDPOINT", self.s3_endpoint, self.s3_allow_loopback_http)
        if (self.s3_access_key_id is None) != (self.s3_secret_access_key is None):
            raise ValueError("Set both AXIOM_S3_ACCESS_KEY_ID and AXIOM_S3_SECRET_ACCESS_KEY")
        if self.s3_sse == "aws:kms" and not self.s3_kms_key_id:
            raise ValueError("AXIOM_S3_SSE=aws:kms needs AXIOM_S3_KMS_KEY_ID")
        if self.s3_kms_key_id and self.s3_sse != "aws:kms":
            raise ValueError("AXIOM_S3_KMS_KEY_ID is used only with AXIOM_S3_SSE=aws:kms")
        if self.s3_sse not in S3_SSE_MODES:
            raise ValueError("AXIOM_S3_SSE must be AES256, aws:kms or none")
        if self.s3_checks not in S3_CHECK_MODES:
            raise ValueError("AXIOM_S3_CHECKS must be auto or strict")
        if self.s3_versioning not in S3_VERSIONING_MODES:
            raise ValueError("AXIOM_S3_VERSIONING must be off or required")
        if not 1 <= self.s3_orphan_grace_days <= 3650:
            raise ValueError("AXIOM_S3_ORPHAN_GRACE_DAYS must be between 1 and 3650")

    def _validate_target(self, t: S3Target) -> None:
        """ADR-028/029: a separate, fully specified write-once bucket."""
        import re  # noqa: PLC0415

        e = t.env
        if not t.bucket:
            stray = [
                f"{e}_{name}"
                for name, value in (
                    ("ENDPOINT", t.endpoint),
                    ("PREFIX", t.prefix),
                    ("LOCK_MODE", t.lock_mode),
                )
                if value
            ]
            if stray or t.lock_days:
                raise ValueError(f"{', '.join(stray) or e + '_LOCK_DAYS'} need(s) {e}_BUCKET")
            return
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", t.bucket):
            raise ValueError(f"{e}_BUCKET is not a valid bucket name")
        if t.prefix and not re.fullmatch(r"([A-Za-z0-9_-]+/)+", t.prefix):
            raise ValueError(f"{e}_PREFIX must look like 'name/' or 'a/b/'")
        _check_s3_endpoint(f"{e}_ENDPOINT", t.endpoint, self.s3_allow_loopback_http)
        if t.bucket == self.s3_bucket and t.endpoint == self.s3_endpoint:
            raise ValueError(
                f"{e}_BUCKET must not be the application's bucket: it has to survive the loss "
                "or compromise of primary storage"
            )
        if (t.access_key_id is None) != (t.secret_access_key is None):
            raise ValueError(f"Set both {e}_ACCESS_KEY_ID and {e}_SECRET_ACCESS_KEY")
        if t.sse not in S3_SSE_MODES:
            raise ValueError(f"{e}_SSE must be AES256, aws:kms or none")
        if (t.sse == "aws:kms") != bool(t.kms_key_id):
            raise ValueError(f"{e}_KMS_KEY_ID goes with {e}_SSE=aws:kms")
        if t.lock_mode not in BACKUP_LOCK_MODES:
            raise ValueError(f"{e}_LOCK_MODE must be GOVERNANCE or COMPLIANCE")
        if bool(t.lock_mode) != (t.lock_days > 0):
            raise ValueError(f"{e}_LOCK_MODE and {e}_LOCK_DAYS go together")
        if not 0 <= t.lock_days <= 36500:
            raise ValueError(f"{e}_LOCK_DAYS must be between 1 and 36500")

    def _validate_audit(self) -> None:
        """ADR-029: the checkpoint key is a separate Ed25519 seed."""
        if self.audit_signing_key:
            seed = _b64_key("AXIOM_AUDIT_SIGNING_KEY", self.audit_signing_key)
            if self.signing_key and seed == _b64_key("AXIOM_SIGNING_KEY", self.signing_key):
                raise ValueError(
                    "AXIOM_AUDIT_SIGNING_KEY must differ from AXIOM_SIGNING_KEY: the API holds "
                    "the signing key, and must not be able to sign audit checkpoints"
                )
            if signing_key_id(seed) in self.signing_revoked_keys:
                raise ValueError("AXIOM_AUDIT_SIGNING_KEY is listed in AXIOM_SIGNING_REVOKED_KEYS")
        for i, key in enumerate(self.audit_trusted_keys, 1):
            _b64_key(f"AXIOM_AUDIT_TRUSTED_KEYS entry {i}", key)  # 32 raw bytes
        if self.audit_retention_days and not 30 <= self.audit_retention_days <= 36500:
            raise ValueError("AXIOM_AUDIT_RETENTION_DAYS must be 0 (keep) or 30 to 36500")
        if (
            self.audit_s3_bucket
            and self.audit_s3_bucket == self.backup_s3_bucket
            and self.audit_s3_endpoint == self.backup_s3_endpoint
        ):
            raise ValueError(
                "AXIOM_AUDIT_S3_BUCKET must not be the backup bucket: the audit trail needs its "
                "own lock period, credentials and administrators"
            )

"""Where Axiom's secrets come from, and what each one is (ADR-025).

Every secret setting ``AXIOM_X`` can be given either as the variable itself or as
``AXIOM_X_FILE``, the path of a file holding the value. File delivery is what external secret
managers provide without code in Axiom:

* Docker and Kubernetes secrets (``/run/secrets/...``, mounted volumes);
* systemd credentials (``LoadCredential=`` / ``LoadCredentialEncrypted=``, under
  ``$CREDENTIALS_DIRECTORY``);
* HashiCorp Vault Agent or OpenBao templates;
* the AWS Secrets Manager, Azure Key Vault and Google Secret Manager CSI drivers.

So Axiom needs no SDK for any of them and stays provider-neutral.

A ``_FILE`` path must be absolute and name a regular file of at most 64 KiB that only its
owner may write. A file others may read is accepted, because Kubernetes mounts secrets 0644
inside the container, and the guide says how to tighten that. One trailing newline is
removed. Setting both ``AXIOM_X`` and ``AXIOM_X_FILE``, or an empty or unreadable file, stops
start-up. Errors name the variable and the path, never the value.

``INVENTORY`` is the list the guide (docs/deployment/secrets.md) and ``axiom-admin
secrets-check`` are built from; a test keeps the three in step.
"""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

MAX_SECRET_FILE_BYTES = 64 * 1024
# Values that mark a secret as a test or placeholder value (deploy/test, .env.example).
# Server mode refuses them unless AXIOM_ALLOW_TEST_SECRETS=1 (the test suites only).
TEST_MARKERS = ("test-only", "never-commit", "change-me", "changeme", "placeholder")


@dataclass(frozen=True)
class SecretSpec:
    name: str
    purpose: str
    kind: str  # "key" (cryptographic key material) | "credential" | "token"
    sensitivity: str  # "critical" | "high"
    consumers: str
    rotation: str
    blast_radius: str


INVENTORY: tuple[SecretSpec, ...] = (
    SecretSpec(
        "AXIOM_SECRETS_KEY",
        "AES-256-GCM key for stored connector passwords and tokens",
        "key",
        "critical",
        "API (encrypt), runner (decrypt one secret per connector job)",
        "yearly or on suspicion; keep the old key in AXIOM_SECRETS_PREVIOUS_KEYS, then "
        "axiom-admin secrets-rekey",
        "with a database copy: every connector credential of every project",
    ),
    SecretSpec(
        "AXIOM_SECRETS_PREVIOUS_KEYS",
        "earlier connector-secret keys, decrypt only (comma-separated)",
        "key",
        "critical",
        "API, runner",
        "remove once secrets-check shows no secret under them",
        "as AXIOM_SECRETS_KEY for secrets not yet re-encrypted",
    ),
    SecretSpec(
        "AXIOM_SIGNING_KEY",
        "Ed25519 seed signing reports, workflow exports and backup manifests",
        "key",
        "critical",
        "API, runner (after jobs finish), axiom-admin backup",
        "yearly or on suspicion; old public key into AXIOM_SIGNING_TRUSTED_KEYS (or, if "
        "compromised, its id into AXIOM_SIGNING_REVOKED_KEYS and axiom-admin "
        "signatures-resign)",
        "forged signatures on outputs and backups that verifiers trust",
    ),
    SecretSpec(
        "AXIOM_SERVICE_TOKEN",
        "bearer token between the web server (BFF) and the API",
        "token",
        "critical",
        "API, web server",
        "on suspicion or staff change; set the same new value on both and restart",
        "full API access as the BFF (every signed-in user's rights still apply in server mode)",
    ),
    SecretSpec(
        "AXIOM_OIDC_CLIENT_SECRET",
        "OpenID Connect client secret",
        "credential",
        "high",
        "API (token exchange)",
        "per the provider's policy; add the new secret at the provider, switch, remove the old",
        "an attacker can complete sign-ins as this client (still needs a user's login)",
    ),
    SecretSpec(
        "AXIOM_DATABASE_URL",
        "PostgreSQL address with the app (API) or worker (runner) role's password",
        "credential",
        "critical",
        "API, runner, axiom-admin",
        "ALTER ROLE ... PASSWORD, then update the secret and restart",
        "read and change of all metadata the role may reach (ADR-023 grants)",
    ),
    SecretSpec(
        "AXIOM_DATABASE_MIGRATION_URL",
        "PostgreSQL address with the owner role's password",
        "credential",
        "critical",
        "axiom-migrate, axiom-admin restore",
        "as AXIOM_DATABASE_URL; keep it off the API and runner hosts",
        "schema and all data",
    ),
    SecretSpec(
        "AXIOM_S3_ACCESS_KEY_ID",
        "object storage access key id",
        "credential",
        "high",
        "API, runner, axiom-admin",
        "with AXIOM_S3_SECRET_ACCESS_KEY",
        "identifies the S3 credential",
    ),
    SecretSpec(
        "AXIOM_S3_SECRET_ACCESS_KEY",
        "object storage secret key",
        "credential",
        "critical",
        "API, runner, axiom-admin",
        "create a second access key, switch, delete the old one (or use instance roles)",
        "every project's stored content in the bucket (ADR-024)",
    ),
    SecretSpec(
        "AXIOM_BACKUP_S3_ACCESS_KEY_ID",
        "off-site backup bucket access key id (ADR-028)",
        "credential",
        "high",
        "axiom-admin backup --push, backup-push, backup-pull, backup-list",
        "with AXIOM_BACKUP_S3_SECRET_ACCESS_KEY",
        "identifies the off-site backup credential",
    ),
    SecretSpec(
        "AXIOM_BACKUP_S3_SECRET_ACCESS_KEY",
        "off-site backup bucket secret key: write-only on backup hosts, read-only for "
        "drills and recovery",
        "credential",
        "high",
        "axiom-admin backup --push, backup-push, backup-pull, backup-list",
        "create a second access key, switch, delete the old one (or use instance roles)",
        "writer: new copies but no reading or deletion (example policy); reader: encrypted "
        "archives, unreadable without the backup identity",
    ),
    SecretSpec(
        "AXIOM_AUDIT_SIGNING_KEY",
        "Ed25519 seed that signs audit checkpoints (ADR-029); must differ from the signing key",
        "key",
        "critical",
        "axiom-admin audit-checkpoint (and audit-verify --report), on one audit host only",
        "yearly or on suspicion: new key, add the old public key to AXIOM_AUDIT_TRUSTED_KEYS "
        "(or the revoked list if it leaked)",
        "forged checkpoints for a rewritten audit trail; external copies already locked stay "
        "trustworthy evidence",
    ),
    SecretSpec(
        "AXIOM_AUDIT_S3_ACCESS_KEY_ID",
        "external audit bucket access key id (ADR-029)",
        "credential",
        "high",
        "axiom-admin audit-checkpoint, audit-verify, audit-export, audit-purge",
        "with AXIOM_AUDIT_S3_SECRET_ACCESS_KEY",
        "identifies the external audit credential",
    ),
    SecretSpec(
        "AXIOM_AUDIT_S3_SECRET_ACCESS_KEY",
        "external audit bucket secret key: put, get and list only, never delete",
        "credential",
        "high",
        "axiom-admin audit-checkpoint, audit-verify, audit-export, audit-purge",
        "create a second access key, switch, delete the old one (or use instance roles)",
        "reading audit events (ids and actions, no data values); adding objects, which "
        "verification rejects unless signed by a trusted audit key",
    ),
    SecretSpec(
        "AXIOM_METRICS_TOKEN",
        "bearer token for /api/v1/metrics",
        "token",
        "high",
        "API, the metrics scraper",
        "on suspicion; update the scraper and the API together",
        "operational metrics only (no data, ids or names)",
    ),
    SecretSpec(
        "ANTHROPIC_API_KEY",
        "key for the optional AI copilot provider",
        "credential",
        "high",
        "API (copilot only)",
        "per the provider console; revoke the old key there",
        "spend on the account; prompts never contain rows unless the user opted in (ADR-012)",
    ),
)

SECRET_NAMES = tuple(s.name for s in INVENTORY)


def source_of(name: str) -> str:
    """``env``, ``file`` or ``unset`` (never the value)."""
    if os.environ.get(name + "_FILE"):
        return "file"
    return "env" if os.environ.get(name) else "unset"


def read_secret(name: str) -> str | None:
    """The value of ``name`` or of the file named by ``name_FILE``; None if neither is set."""
    direct = os.environ.get(name) or None
    path_text = os.environ.get(name + "_FILE") or None
    if direct is not None and path_text is not None:
        raise ValueError(f"Set {name} or {name}_FILE, not both")
    if path_text is None:
        return direct
    return _read_file(name, Path(path_text))


def _read_file(name: str, path: Path) -> str:
    where = f"{name}_FILE ({path})"
    if not path.is_absolute():
        raise ValueError(f"{where} must be an absolute path")
    try:
        st = path.stat()  # follows links: Kubernetes mounts secrets through symbolic links
    except OSError as exc:
        raise ValueError(f"{where} cannot be read: {type(exc).__name__}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{where} is not a regular file")
    if sys.platform != "win32" and st.st_mode & 0o022:
        raise ValueError(f"{where} can be changed by other users (chmod go-w)")
    if st.st_size > MAX_SECRET_FILE_BYTES:
        raise ValueError(f"{where} is larger than 64 KiB")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{where} cannot be read: {type(exc).__name__}") from exc
    value = text[:-1] if text.endswith("\n") else text
    value = value[:-1] if value.endswith("\r") else value
    if not value.strip():
        raise ValueError(f"{where} is empty")
    return value


def looks_like_test_value(value: str | None) -> bool:
    return bool(value) and any(m in value.lower() for m in TEST_MARKERS)  # type: ignore[union-attr]

# Secrets and keys (ADR-025)

For operators of a server-mode deployment. This guide covers:

- what each secret and key is for, and who uses it;
- how to deliver secrets from a secret manager;
- how to move an existing deployment over to that;
- how to rotate keys;
- what to do when a secret leaks.

Local mode (one person, one computer) needs none of this. There, Axiom creates its keys
under `AXIOM_HOME/secrets/` with owner-only permissions.

`axiom-admin secrets-check` shows, for every secret:

- whether it is configured and where it comes from (variable or file);
- the ids of the keys in use (never the values);
- how many stored secrets and signatures each key protects;
- any problems. It exits 1 if there are any.

## 1. Inventory

### Secrets set by the operator

| Variable | Purpose | Kind | Sensitivity | Used by | Rotation | If it leaks |
| --- | --- | --- | --- | --- | --- | --- |
| `AXIOM_SECRETS_KEY` | AES-256-GCM key for stored connector passwords and tokens | key | critical | API (encrypts), runner (decrypts one secret per connector job) | yearly or on suspicion (§4.1) | with a copy of the database: every connector credential of every project |
| `AXIOM_SECRETS_PREVIOUS_KEYS` | earlier connector keys, decrypt only | key | critical | API, runner | remove once `secrets-check` shows nothing under them | as above, for secrets not yet re-encrypted |
| `AXIOM_SIGNING_KEY` | Ed25519 seed that signs reports, workflow exports, backup manifests and backup archive signatures | key | critical | API, runner (after a job ends), `axiom-admin backup` | yearly or on suspicion (§4.2) | forged signatures that verifiers trust |
| `AXIOM_SERVICE_TOKEN` | bearer token between the web server (BFF) and the API | token | critical | API, web server | on suspicion or staff change (§4.3) | API calls as the BFF; signed-in users' project rights still apply |
| `AXIOM_OIDC_CLIENT_SECRET` | OpenID Connect client secret | credential | high | API | per the provider's policy (§4.4) | someone can finish sign-ins as this client; they still need a user's login |
| `AXIOM_DATABASE_URL` | PostgreSQL address with the app (API) or worker (runner) role's password | credential | critical | API, runner, `axiom-admin` | §4.5 | read and change of all metadata the role may reach (ADR-023 grants) |
| `AXIOM_DATABASE_MIGRATION_URL` | PostgreSQL address with the owner role's password | credential | critical | `axiom-migrate`, `axiom-admin restore` | §4.5; keep it off API and runner hosts | the schema and all data |
| `AXIOM_S3_ACCESS_KEY_ID` | object storage access key id | credential | high | API, runner, `axiom-admin` | with the secret key | identifies the credential |
| `AXIOM_S3_SECRET_ACCESS_KEY` | object storage secret key | credential | critical | API, runner, `axiom-admin` | §4.6 (or use instance roles and have no key at all) | every project's stored content (ADR-024) |
| `AXIOM_BACKUP_S3_ACCESS_KEY_ID` / `AXIOM_BACKUP_S3_SECRET_ACCESS_KEY` | off-site backup bucket credentials (ADR-028): write-only on backup hosts, read-only for drills and recovery | credential | high | `axiom-admin backup --push`, `backup-push`, `backup-pull` | with the provider's key policy; or use instance roles | the writer key: new copies, but no reading or deletion with the example policy; the reader key: encrypted archives only, useless without the backup identity |
| `AXIOM_AUDIT_SIGNING_KEY` | Ed25519 seed that signs audit checkpoints (ADR-029). Must differ from `AXIOM_SIGNING_KEY` | key | critical | `axiom-admin audit-checkpoint` on one audit host only, never the API or runners | yearly or on suspicion: new key with `keygen signing`, the old public key into `AXIOM_AUDIT_TRUSTED_KEYS` (or its id into the revoked list if it leaked) | forged checkpoints for a rewritten audit trail. External copies already under Object Lock stay trustworthy |
| `AXIOM_AUDIT_S3_ACCESS_KEY_ID` / `AXIOM_AUDIT_S3_SECRET_ACCESS_KEY` | external audit bucket credentials (ADR-029): put, get and list, never delete | credential | high | `axiom-admin audit-checkpoint`, `audit-verify`, `audit-export`, `audit-purge` | with the provider's key policy, or use instance roles | reading audit events (ids and actions, no data values); added objects are rejected unless signed by a trusted audit key |
| `AXIOM_METRICS_TOKEN` | bearer token for `/api/v1/metrics` | token | high | API, metrics scraper | on suspicion | operational metrics only (no data, ids or names) |
| `ANTHROPIC_API_KEY` | optional AI copilot provider key | credential | high | API (copilot only) | in the provider console | spending on the account. Prompts contain no rows unless the user opted in (ADR-012) |

### Not secret, but must be authentic

| Variable | Purpose |
| --- | --- |
| `AXIOM_BACKUP_RECIPIENT` | X25519 public key that backups are encrypted for (ADR-020) |
| `AXIOM_KEY_ESCROW_RECIPIENT` | X25519 public key that key escrow files are encrypted for. It must differ from the backup recipient |
| `AXIOM_SIGNING_TRUSTED_KEYS` | public keys of earlier signing keys whose signatures still count |
| `AXIOM_SIGNING_REVOKED_KEYS` | ids of signing keys whose signatures must never count |
| `AXIOM_AUDIT_TRUSTED_KEYS` | public keys of audit checkpoint keys whose checkpoints count. Whoever can add a key here can make forged checkpoints look valid |
| `AXIOM_AUDIT_S3_BUCKET`, `_ENDPOINT`, `_LOCK_MODE`, `_LOCK_DAYS` | where the external audit trail goes and how long it is locked |
| `AXIOM_BACKUP_S3_BUCKET`, `_ENDPOINT`, `_LOCK_MODE`, `_LOCK_DAYS` | where off-site copies go and how long they are locked; a changed bucket would send copies elsewhere |

An attacker who could change these could get new backups encrypted to their own key, or
make forged signatures look trusted. Change them only through the same controlled path as
the secrets.

### Keys kept offline

| Key | Purpose | Where |
| --- | --- | --- |
| Backup identity (`axiom-admin backup-keygen`) | decrypts backups | offline. Axiom refuses to create it inside `AXIOM_HOME`, and refuses to load it unless only its owner can read it |
| Key escrow identity (the same command, a second key) | decrypts key escrow files | offline, held by different people from the backup identity if possible |

### Kept or created by Axiom

| Item | Protection |
| --- | --- |
| `AXIOM_HOME/secrets/service_token`, `connector_key`, `artifact_signing_key` | local mode only. They are created with mode 0600 and are never overwritten. A copy readable by others, or a symbolic link, is refused. In server mode the connector and signing keys must come from you; `secrets-check` flags workspace copies |
| `AXIOM_HOME/secrets/model_signing_key` | an HMAC-SHA256 key that authenticates trained model files before they are loaded. It is per workspace and owner-only, and it is left out of backups (retrain, or escrow it). Readable by job processes, which load models |
| Session cookies | random 256-bit tokens. Only their SHA-256 is stored. They expire after inactivity or a maximum lifetime (ADR-022) |
| Connector passwords and tokens | AES-256-GCM in the database, tagged with the id of the key that encrypted them. Never returned by the API, never logged, never put in job payloads |

## 2. Delivering secrets from a secret manager

Each variable above can be given directly, or as `NAME_FILE` holding the path of a file that
contains the value. Most secret managers deliver secrets as files, so Axiom needs no SDK for
any of them:

| Secret manager | How |
| --- | --- |
| systemd | `LoadCredential=axiom-secrets-key:/etc/credstore/axiom-secrets-key` (or `LoadCredentialEncrypted=`, TPM-bound) and `Environment=AXIOM_SECRETS_KEY_FILE=%d/axiom-secrets-key` |
| Docker / Compose secrets | `secrets:` mounted at `/run/secrets/<name>`; `AXIOM_SECRETS_KEY_FILE=/run/secrets/axiom_secrets_key` |
| Kubernetes | a Secret mounted as a volume (`defaultMode: 0400`); `AXIOM_..._FILE=/var/run/axiom/<key>` |
| HashiCorp Vault / OpenBao | Vault Agent template rendering to a tmpfs file (mode 0400) |
| AWS Secrets Manager, Azure Key Vault, Google Secret Manager | their Secrets Store CSI driver providers, mounted as files |

The rules for a `_FILE` path:

- **Absolute path.** It must be a regular file of at most 64 KiB. Symbolic links are
  followed, because Kubernetes uses them.
- **Writable only by its owner.** A file others may change is refused. A file others may
  read is accepted, because Kubernetes defaults to 0644, but set 0400 or 0440.
- **One trailing newline is removed.**
- **Fails closed.** An empty or unreadable file stops start-up, and so does setting both the
  variable and its `_FILE`. The error names the variable and path, never the value.
- **Location.** Keep the files under `/run` or a credentials directory. The Linux job
  sandbox lets job processes read `/etc`, so don't put secret files there.

The web server reads `AXIOM_SERVICE_TOKEN` or `AXIOM_SERVICE_TOKEN_FILE` the same way.

The runner removes secrets that jobs never need (and their `_FILE` variables) from its
environment once its settings are read. Job processes get settings with those secrets
removed.

### What server mode refuses (fail closed)

- **Missing keys.** `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` must be set (directly or by
  `_FILE`). Axiom never generates them next to the data in server mode.
- **Malformed keys.** A key that isn't base64 or isn't 32 bytes stops start-up, in any mode.
  So does a previous key that repeats another, a revoked-key list that isn't 16-hex-digit
  ids, a current signing key that is itself revoked, and an escrow recipient equal to the
  backup recipient.
- **Test values.** Secrets containing `test-only`, `never-commit`, `change-me`, `changeme`
  or `placeholder` (the markers used in `deploy/test/` and `.env.example`) are refused. Only
  the test suites set `AXIOM_ALLOW_TEST_SECRETS=1`.
- **Unsafe key files.** A key file readable by others or a symbolic link is refused, on
  POSIX systems. On Windows the folder's access control list must be restricted.

### Development and production

- **Separate keys.** Never copy a development workspace's `secrets/` files to a server. Make
  production keys with `axiom-admin keygen` straight into the secret manager.
- **Separate everything else.** Use separate secret-manager paths or projects, database
  roles, buckets and OIDC clients for each environment.
- **Test values stay in tests.** The fixed values in `deploy/test/`, `tests/` and the
  Playwright configuration are public. They are marked `test-only`, so server mode refuses
  them.
- **Repository checks.** `tests/unit/test_secret_management.py::test_no_secrets_are_committed`
  scans tracked files for private keys, cloud and API keys, and base64 Axiom keys. The whole
  Git history was scanned the same way when ADR-025 was written (51 commits, nothing found).

## 3. Moving an existing deployment to managed secrets

Server-mode deployments that ran before ADR-025 may use keys Axiom generated in
`AXIOM_HOME/secrets/`. They now fail at start-up with "Server mode needs AXIOM_SECRETS_KEY
and AXIOM_SIGNING_KEY". To move them:

1. Stop the API and runners.
2. Back up first: `axiom-admin backup`.
3. **Connector key.** Put the content of `AXIOM_HOME/secrets/connector_key` into the secret
   manager as `AXIOM_SECRETS_KEY`. It is the same 32 bytes in base64, so no data changes.
   If several hosts used different keys by mistake, use one as the current key and list the
   others in `AXIOM_SECRETS_PREVIOUS_KEYS`, then run step 7.
4. **Signing key.** Put the content of `AXIOM_HOME/secrets/artifact_signing_key` into the
   secret manager as `AXIOM_SIGNING_KEY`. Existing signatures keep verifying.
5. Set the `_FILE` variables, and the escrow recipient (§5).
6. Start, then run `axiom-admin secrets-check`. Expect a problem for every workspace key
   file still present.
7. If you listed previous keys: `axiom-admin secrets-rekey --confirm`.
8. **Escrow.** Run `axiom-admin keys-escrow <file>` and store the file offline (§5).
9. **Delete the workspace copies.** Securely delete `connector_key` and
   `artifact_signing_key` from every host's `AXIOM_HOME/secrets/`. Run `secrets-check` again:
   it should report no problems.

Any other variable can be moved from a value to `_FILE` one at a time, with a restart.
Nothing stored changes.

Rollback: set the variables back to their values. Workspace key files are needed only in
local mode.

## 4. Rotation runbook

Before any rotation: take a backup, write a key escrow file afterwards, and record the
change (who, when, the old and new key ids) in your change log.

### 4.1 Connector-secret key (`AXIOM_SECRETS_KEY`)

1. Create the new key: `axiom-admin keygen secrets --out /secure/tmp/new.key`, or pipe the
   standard output into the secret manager. Note the printed `key_id`.
2. In the secret manager:
   - set `AXIOM_SECRETS_KEY` to the new key;
   - prepend the old key to `AXIOM_SECRETS_PREVIOUS_KEYS` (comma- or newline-separated).
3. Restart the API and the runners. New and edited secrets use the new key; old ones still
   decrypt.
4. Re-encrypt: run `axiom-admin secrets-rekey` (a dry run), then `secrets-rekey --confirm`.
   This is one transaction, and it is audited.
5. Run `axiom-admin secrets-check`. `connector_secrets_by_key` should show only the new id.
6. Remove the old key from `AXIOM_SECRETS_PREVIOUS_KEYS` and restart.
7. Write a new key escrow file, and destroy the temporary key file.

If you drop a key too early, nothing is lost as long as the key still exists somewhere (the
secret manager's version history, or an escrow file). The affected secrets report
`secrets_key_mismatch` with the key id, and `secrets-check` lists them. Add the key back to
`AXIOM_SECRETS_PREVIOUS_KEYS`.

### 4.2 Signing key (`AXIOM_SIGNING_KEY`), routine rotation

1. Run `axiom-admin keygen signing`. Note the `key_id` and `public_key`.
2. Add the **old** public key to `AXIOM_SIGNING_TRUSTED_KEYS`. Get it with
   `axiom-admin signing-key` before switching.
3. Set `AXIOM_SIGNING_KEY` to the new seed. Restart the API and runners.
4. Publish the new public key wherever verifiers get it. Keep the old one listed: old
   reports, exports and backups still verify.
5. Optionally, `axiom-admin signatures-resign --confirm` moves stored report signatures to
   the new key. It re-hashes each artifact first and keeps the old signature if the content
   doesn't match.

### 4.3 Service token

Generate 32+ random characters, e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
Set the same value for the API and the web server, then restart both together. Requests in
flight during the restart may fail once.

### 4.4 OIDC client secret

Most providers allow two client secrets for a while. Add the new one at the provider,
update `AXIOM_OIDC_CLIENT_SECRET` and restart, then delete the old one at the provider.

### 4.5 Database passwords

1. As an administrator in `psql`, run `\password axiom_app` (and the same for the worker
   and owner roles). It prompts, and sends only a SCRAM hash, so the password never reaches
   a command line or shell history (docs/deployment/postgresql.md).
2. Update the URL secrets and restart the processes that use them.
3. Connections already open keep working until they are recycled. New connections need
   the new password, so restart promptly.

### 4.6 Object storage keys

Create a second access key for the same identity, update the two S3 secrets, restart, and
delete the old key at the provider. Instance or workload roles avoid long-lived keys
entirely: leave both variables unset.

### 4.7 Backup and escrow identities

1. Create a new identity with `backup-keygen`.
2. Set the new public key as `AXIOM_BACKUP_RECIPIENT` (or `AXIOM_KEY_ESCROW_RECIPIENT`).
3. **Keep the old private key** for as long as you keep backups or escrow files encrypted
   for it. They cannot be re-encrypted without it.
4. Write a fresh escrow file after rotating the escrow identity.

## 5. Key backups (escrow), separate from data backups

Data backups (`axiom-admin backup`) never contain keys. They are listed under `excluded` in
the manifest. Without the keys, a restored database's connector secrets cannot be decrypted,
and its signatures cannot be extended. So back up the keys separately:

```bash
axiom-admin backup-keygen /offline/escrow-identity.key     # once; a different key from backups
export AXIOM_KEY_ESCROW_RECIPIENT=<the printed public_key>  # must differ from the backup recipient
axiom-admin keys-escrow /secure/axiom-keys-2026-12-31.enc  # after every key change
```

The escrow file holds:

- the current and previous connector keys;
- the signing seed;
- the workspace's model key, if there is one.

It uses the same authenticated encryption as backups (X25519 + HKDF-SHA256, AES-256-GCM in
authenticated chunks) for a recipient whose private key stays offline. Store escrow files
apart from data backups, under different access, so that one stolen copy holds data or keys
but not both.

To recover: `axiom-admin keys-recover <file> --identity <escrow identity> --out <file>`.
That writes the keys to a new owner-only file outside `AXIOM_HOME`. Load them into the
secret manager, then destroy the file.

## 6. Emergency: a secret or key is compromised

**Within the first hour:**

1. **Contain.** Revoke or replace the credential at its source, per the table below.
   Restart the affected processes.
2. **Preserve evidence.** Export the audit log (`/admin/audit`, or the `audit_events`
   table) and the process logs before they rotate. Run `axiom-admin audit-verify`.
3. **Scope.** Use the inventory's "if it leaks" column to see what the secret opened, then
   look for its use in the audit log, the database logs and the provider's access logs.

| Compromised | Do |
| --- | --- |
| `AXIOM_SECRETS_KEY` | **Assume every connector credential leaked.** Rotate the key (§4.1, including rekey), and change every connector's password or token at its source system (re-enter it in Axiom). The key alone opens nothing; it matters together with a database copy, so also check how the database could have been read |
| `AXIOM_SIGNING_KEY` | New key (`keygen signing`). Put the old key's id in `AXIOM_SIGNING_REVOKED_KEYS`, and **remove** its public key from `AXIOM_SIGNING_TRUSTED_KEYS`. Restart. Run `axiom-admin signatures-resign --revoked-only --confirm` (re-hashes every stored report before re-signing). Tell verifiers that signatures by the old key id are void. A forger can set any `signed_at`, so none are trustworthy. Re-sign workflow exports and backups by making them again |
| Service token or metrics token | New value (§4.3); restart. Check the request log for use from unexpected addresses |
| OIDC client secret | Rotate at the provider (§4.4). Run `axiom-admin sessions-revoke` for any account that may have been impersonated, or end all sessions |
| Database password | Rotate the role's password (§4.5). Review `pg_stat_activity` and the database logs. If it was the owner role, check the schema and `alembic_version` |
| S3 key | Deactivate the key at the provider (§4.6). Review the bucket's access logs. Run `axiom-admin storage-check` |
| Backup identity | Make a new identity and recipient (§4.7). Treat every backup encrypted for the old key as disclosed. Delete those you can, and judge the data exposure |
| Escrow identity | Rotate every key in the escrow file (§4.1, §4.2), make a new escrow identity, and write a new escrow file |
| Workspace key file (local) | Delete it, and treat its data as above |

**Afterwards:** write a new key escrow file, run `axiom-admin secrets-check` (expect no
problems), record what happened, and review how the secret got out.

**Recovery when a key is lost (not leaked):**

| Lost key | Recovery |
| --- | --- |
| Connector key | Restore it from the escrow file or the secret manager's history. Otherwise connector secrets must be entered again (the connections themselves are kept) |
| Signing key | Nothing is lost: make a new one; old signatures still verify with the trusted public key |
| Backup identity | Backups encrypted for it cannot be restored. Make a new identity and take a new backup now |

## 7. Cryptography in use (reviewed for ADR-025)

| Use | Construction | Review |
| --- | --- | --- |
| Connector secrets | AES-256-GCM (`cryptography`); a random 96-bit nonce per encryption; associated data `axiom-secret\n<secret id>\n<project id>`; key id = SHA-256(label + key), first 16 hex digits | Nonces come from `secrets.token_bytes` and a new one is drawn for every encryption, including rotation. Rotate well before 2³² encryptions per key (connector secrets number in the thousands). A ciphertext moved to another secret or project fails authentication (tested) |
| Backups and escrow | X25519 with a new ephemeral key per file, HKDF-SHA256 (random 32-byte salt) to an AES-256-GCM key; STREAM chunks with nonce = random 7-byte prefix, 32-bit counter, last-chunk flag; associated data = SHA-256 of magic + header | The key is new for every file and nonces are unique within it (tested). Reordering, truncation and header changes fail. Unchanged format, version 1 |
| Signatures | Ed25519 over `axiom-signature/1\n` + canonical JSON (sorted keys, no spaces) | Domain-separated (a bare statement does not verify); the key id is checked against the embedded key; trust comes only from configured keys; revocation overrides trust (tested). Unchanged format |
| Model files | HMAC-SHA256 over the pickle bytes, checked with `hmac.compare_digest` before `pickle.loads` | Unchanged. The key is per workspace, so models move between workspaces only by retraining or by escrowing the key |
| Tokens | `secrets.token_urlsafe(32)`; session tokens stored as SHA-256; constant-time comparison | Unchanged |

All random values come from the operating system's CSPRNG (`secrets`, `os.urandom`, and the
`cryptography` library's key generation). No encryption format was changed by ADR-025.

# ADR-025: Secret management and key lifecycle

- Status: accepted (2026-12-31)
- Builds on ADR-016 (connector secrets), ADR-017 (signatures), ADR-020 (encrypted backups),
  ADR-023 (database roles) and ADR-024 (object storage). Guide and runbooks:
  [deployment/secrets.md](../deployment/secrets.md).

## Context

An inventory of every secret and cryptographic operation found these sound:

- The cryptography: AES-256-GCM with random nonces and secret/project-bound associated data
  for connector secrets; per-file X25519/HKDF/AES-GCM STREAM for backups; domain-separated
  Ed25519 for signatures; HMAC-SHA256 for model files; `secrets` / `os.urandom` everywhere.
- Hygiene: secrets have `repr=False`, are left out of backups, are removed from job
  environments, and are never returned by the API.

The gaps:

1. **Delivery.** Secrets could only be given as environment variables. Secret managers
   deliver files, so operators had to write wrappers.
2. **Keys next to data.** If `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` were unset, the
   keys were generated inside `AXIOM_HOME`, beside the metadata and blobs, also in server
   mode. A copy of the workspace then carried its own keys.
3. **Rotation.**
   - The connector key had a key id but no keyring: a new key made every stored secret
     unreadable.
   - Signing keys could be added to a trusted list, but not revoked.
   - There was nothing to move existing data onto a new key.
4. **Key files.** Their permissions were set at creation but not checked when read, so a
   copy readable by others was used silently. Backup identities were not checked either.
5. **Failing late.** Malformed keys failed at first use (a connector job, a report render)
   instead of at start-up. Test and placeholder values were accepted in server mode.
6. **Key backups.** Data backups rightly exclude keys, but there was no protected way to
   back the keys up.
7. **Logs** had no second line of defence against a library or future change writing a
   secret.

## Decision

1. **`NAME_FILE` for every secret** (`secret_sources.read_secret`), with an inventory in
   code (`INVENTORY`) that the guide and `secrets-check` follow; a test keeps them in step.
   - The path must be absolute, the file regular, at most 64 KiB, and not writable by
     others.
   - Setting both forms, or giving an empty or unreadable file, stops start-up.
   - Errors name the variable, never the value.
   - The web server's service token supports it too, and so does `ANTHROPIC_API_KEY` for
     the copilot.
   - This is provider-neutral, with no SDK: systemd credentials, Docker/Kubernetes
     secrets, Vault Agent and the cloud CSI drivers all deliver files.
2. **Fail closed in server mode.**
   - `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` are required. In server mode the code
     paths that would generate them inside `AXIOM_HOME` refuse.
   - Secrets carrying the repository's test or placeholder markers are refused, unless
     `AXIOM_ALLOW_TEST_SECRETS=1`, which only the test suites set.
   - In every mode, malformed keys, duplicate previous keys, a revoked current signing key
     and an escrow recipient equal to the backup recipient stop start-up.
3. **Key ids and versioning.** Every key has a public fingerprint:
   - connector keys: SHA-256(label + key), 16 hex digits;
   - signing keys: SHA-256(public key), 16 hex digits;
   - backup and escrow keys: SHA-256(public key), 16 hex digits;
   - model keys: SHA-256(label + key), 16 hex digits.

   Ciphertexts and signatures record the id. `secrets-check` counts stored items per id.
4. **Rotation without data loss.**
   - **Connector secrets:** a keyring holds `AXIOM_SECRETS_KEY` (current) and
     `AXIOM_SECRETS_PREVIOUS_KEYS` (decrypt only), and the key is chosen by the stored id.
     `axiom-admin secrets-rekey` (a dry run unless `--confirm`; one transaction; audited)
     re-encrypts with a new nonce and the same associated data. A secret under an unknown
     key is left alone and reported, never destroyed.
   - **Signing:** `AXIOM_SIGNING_REVOKED_KEYS` overrides trust, including keys named
     explicitly at verification. `axiom-admin signatures-resign` replaces stored
     signatures, but only after re-hashing each artifact against its recorded digest and
     size.
5. **Key files** (`axiom_engine.keyfiles`): created with `O_EXCL` and mode 0600, never
   overwritten. On POSIX, a key file readable or writable by others, or a symbolic link, is
   refused on read. This covers the connector, signing, model and service-token files and
   backup identities. `keygen`, `backup-keygen` and the escrow commands refuse paths inside
   `AXIOM_HOME`.
6. **Key escrow, separate from data backups.**
   - `axiom-admin keys-escrow` writes the current and previous connector keys, the signing
     seed and the model key into a file encrypted for `AXIOM_KEY_ESCROW_RECIPIENT`. It
     reuses the ADR-020 encrypted-file format unchanged.
   - That recipient must differ from the backup recipient, so the holder of one offline key
     gets data or keys, not both.
   - `keys-recover` writes the keys to a new owner-only file.
7. **Log redaction** (`observability.RedactingFormatter`): every configured secret value of
   8+ characters is replaced by `[redacted]` in each formatted line, exception text
   included. Database passwords are covered both raw and percent-decoded. This is defence in
   depth, on top of the existing controls (`repr=False`, `hide_parameters`, error codes
   only).
8. **Separate purposes**, stated and tested. Encryption keys (AES connector key, X25519
   backup and escrow keys) and signing keys (Ed25519 deployment key, HMAC model key) are
   different keys and algorithms with different holders. Backups are *signed* with the
   deployment key and *encrypted* for an offline recipient.
9. **Repository hygiene.** A test scans tracked files for private keys, cloud, API and
   GitHub tokens, and base64 Axiom keys. Fixed test values exist only in test code and
   test service configuration, and are marked `test-only`. The whole Git history (51
   commits) was scanned once with the same patterns: nothing found.
10. **Documented procedures:** the inventory with classification, a migration path for
    existing deployments, a rotation runbook per secret, revocation, compromise response
    and loss recovery (docs/deployment/secrets.md).

No encryption or signature format changed. The connector ciphertext layout, the backup file
format (version 1) and the signature envelope (`axiom-signature/1`) are read and written as
before. There is no migration, so no backward-compatibility layer is needed.

## Not done

- No built-in client for a specific secret manager, and no HSM or KMS-backed signing or
  envelope encryption. The `_FILE` interface is where such a provider plugs in, and a KMS
  data-key wrapper would be a new, versioned format.
- Secrets are read once at start-up. A rotation needs a restart (rolling, for several
  hosts).
- Log redaction matches exact values. A secret split or transformed by a library (for
  example JSON-escaped quotes) can still slip through. It is a safety net, not a guarantee.
- Windows has no POSIX modes. There, key-file protection relies on the folder's access
  control list, which Axiom does not check.
- The model key is per workspace and is not rotated. Models are retrained or the key is
  escrowed.
- Secrets in process memory, swap or core dumps are the host's concern. Disable core dumps
  for the services.

## Consequences

- **Breaking (server mode):**
  - `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` must be supplied;
  - test-marked secrets are refused;
  - key files that others may read are refused (all modes, POSIX).

  The migration in the guide (§3) moves existing workspace keys into a secret manager
  without changing data.
- New `axiom-admin` commands: `keygen`, `secrets-check`, `secrets-rekey`,
  `signatures-resign`, `keys-escrow`, `keys-recover`.
- New settings: `*_FILE` forms, `AXIOM_SECRETS_PREVIOUS_KEYS`,
  `AXIOM_SIGNING_REVOKED_KEYS`, `AXIOM_KEY_ESCROW_RECIPIENT`, `AXIOM_ALLOW_TEST_SECRETS`.
- No schema migration, no new dependency.

## References

- NIST SP 800-38D (GCM: nonce uniqueness, the 2³² random-nonce limit per key); NIST
  SP 800-57 Part 1 (key management: cryptoperiods, key states, compromise recovery).
- OWASP Secrets Management Cheat Sheet.
- systemd credentials (`LoadCredential=`, `$CREDENTIALS_DIRECTORY`); Kubernetes Secrets as
  volumes; Secrets Store CSI Driver.
- RFC 8032 (Ed25519); RFC 5869 (HKDF); RFC 7748 (X25519).

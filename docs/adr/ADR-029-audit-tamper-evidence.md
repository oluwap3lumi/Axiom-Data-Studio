# ADR-029: Audit coverage, append-only storage and externally anchored tamper evidence

- Status: accepted (2027-01-01)
- Extends: ADR-013 (server-mode audit log), ADR-017 / P8.5 (signed envelopes), ADR-023 (PostgreSQL roles), ADR-024 (object storage), ADR-025 (keys), ADR-027 (operations monitoring), ADR-028 (Object Lock off-site copies)
- Guide and runbook: [docs/operations/audit.md](../operations/audit.md)

## Context

ADR-013 gave server mode a hash-chained `audit_events` table and `axiom-admin audit-verify`.
A review against the audit requirements found:

- **Coverage gaps.** Lock-outs were not recorded. Reads of row data and document text
  through JSON endpoints were not recorded; only downloads were. Some commands changed
  state or checked evidence without an event: `backup-pull`, `keys-escrow`,
  `keys-recover`, `audit-verify` and `axiom-migrate`. Others, such as `set-pool`,
  recorded events without the operator's identity or host.
- **The chain could be rewritten.** Anyone with write access to the table could recompute
  every hash. The database owner could `UPDATE` or `DELETE` events, and the chain only
  showed breaks, never a consistent replacement or a cut-off tail.
- **Verification stopped at the first break**, and had no way to check the database
  against anything outside it.
- No retention, archival or export, and no alert for a verification that never ran
  externally.

## Decision

1. **Coverage** (`auth/audit.py`, `main.py`, `routes/auth.py`, `admin*.py`, `migrate.py`):
   - `sign_in_lockout` is recorded when a lock-out starts. It carries a pseudonymised
     client address (`addr-<hash>`) and the lock-out length.
   - `DATA_READ_ROUTES` (previews, profile, scatter, node-run output preview, a document,
     its annotations) are audited like downloads.
   - Every `axiom-admin` command is classified. A test fails when a new command is neither
     read-only nor audited. Audited commands use `cli_event`, which records the OS user and
     host and maps the outcome to a status.
   - Targets are masked with the observability sensitive-name rule and bounded in size.
     The backup audit key `signature_trusted` was renamed `trusted_signer` so the masking
     did not hide it; we did not weaken the masking.
2. **Append-only storage** (migration `0019_audit_checkpoints`):
   - Triggers on `audit_events` and the new `audit_checkpoints` refuse `UPDATE`, `DELETE`
     and `TRUNCATE`, including for the owner.
   - PostgreSQL: one trigger function allows a `DELETE` on `audit_events` only inside a
     transaction that set `axiom.audit_purge = on`. That is the retention purge, which
     needs the owner connection.
   - The application role keeps only `SELECT, INSERT` on both tables; the worker role has
     none.
   - The migration adds objects only, and its downgrade removes them.
3. **Signed checkpoints with their own key** (`audit_trail.py`):
   - `axiom-admin audit-checkpoint` verifies the chain since the last checkpoint and
     refuses to sign a broken one. It then signs an `axiom-signature/1` statement:
     - checkpoint number;
     - newest event seq, hash and time;
     - the segment of events since the previous checkpoint (sha256, count, bytes);
     - the sha256 of the previous envelope.
   - The statement goes into `audit_checkpoints`.
   - The key `AXIOM_AUDIT_SIGNING_KEY` must differ from `AXIOM_SIGNING_KEY`, and settings
     validation enforces this. The API holds the ordinary signing key and must not be able
     to sign away a rewritten history.
   - In server mode, the API's key is not trusted for checkpoints. Verifiers trust
     `AXIOM_AUDIT_TRUSTED_KEYS`, the configured audit key, and `--public-key`.
4. **External append-only destination.** Checkpoints and JSON Lines segments are copied to
   a separate S3 bucket with versioning and Object Lock (`AXIOM_AUDIT_S3_*`). The ADR-028
   `Offsite` class is generalised to both buckets, so no new dependency is needed.
   - Copies are never replaced.
   - The stored checksum, encryption and lock are read back after each write.
   - Server mode requires SSE and a lock.
   - The application and backup buckets are refused as destinations.
   - IAM and bucket policies in `deploy/audit/aws/` deny deletes and bucket changes to the
     writer.
5. **Verification** (`audit-verify`, `verify_archive`, `scripts/audit_verify_standalone.py`):
   - Reports every problem (up to 100) with a kind, not just the first break.
   - Checks each event's hash and its link, gaps, the start, and every checkpoint's
     signature, trust, numbering and links.
   - Checks that events at checkpoint positions still have the signed hashes
     (`history_rewritten`) and that the chain reaches the newest checkpoint
     (`truncated`).
   - Compares the database checkpoints with the external ones (`checkpoint_deleted`,
     `checkpoint_mismatch`). With `--segments`, every external segment is checked against
     its signed sha256 and the database.
   - Exit codes are 0/1/2. `--report` writes a signed, owner-only, never-overwritten
     report.
   - The standalone script needs only `cryptography` and no Axiom code or database.
6. **Retention** (`audit-purge`):
   - Dry run by default, with a minimum of 30 days.
   - Removes events only up to a checkpoint that is older than the cutoff, trusted, and
     present externally together with its segment.
   - Verification then anchors at that checkpoint.
   - The bucket's lock and lifecycle are the archive policy.
7. **Operations.** Both commands record every run in `ops_runs`.
   - New alerts: `AxiomAuditCheckpointFailed`, `AxiomAuditCheckpointTooOld` (3 h) and
     `AxiomAuditCheckpointNeverRun`. `AxiomAuditChainBroken` now covers checkpoints and
     the external copy.
   - Hourly and daily systemd timers, and the key and bucket credentials in separate
     root-only environment files.

## Trust boundaries

- The hash chain gives **integrity of a history as stored**: it detects a changed, removed
  or moved event.
- The triggers and role grants give **prevention against the application and workers**,
  and against accidental owner changes.
- Only the externally locked, separately signed checkpoints give **detection against a
  database administrator**. This holds only if the audit key and the bucket are controlled
  by someone else.
- A fully privileged operator who controls the database, the audit key, the bucket account
  and the monitoring can rewrite everything, undetectably from inside the system. Against
  that, only copies held by an independent party help: auditor exports, or a bucket in
  another organisation.
- Events written after the last checkpoint can be removed without detection until the next
  checkpoint runs. The evidence RPO is the checkpoint interval (1 h by default).

## Consequences

- **Breaking for scripts:**
  - `audit-verify` output now has `problems`, `warnings`, `checkpoints` and
    `segments_checked`;
  - exit 1 means a check failed and 2 means unusable input;
  - owner `UPDATE`/`DELETE` on audit tables now fails;
  - backup and restore audit targets use `trusted_signer`.
- More audit events in server mode, one per data-preview read. An event is about 0.5 KB.
- Restoring a database from backup is reported as `truncated` or `checkpoint_deleted`.
  That is a true statement of lost events, and the runbook explains it.
- SQLite purge drops and re-creates the delete trigger inside one transaction, using the
  exact SQL the migration stored.

## Alternatives considered

- **Sending events to a log service (syslog, SIEM) as the only external record.** It depends
  on that service's retention and access control, which Axiom cannot verify. Operators can
  still forward the JSON logs. Checkpoints under Object Lock can be verified by Axiom and by
  anyone with the public key.
- **A transparency log / Merkle tree with inclusion proofs (RFC 9162 style).** It gives
  efficient proofs for single events to third parties. That is not needed for one operator,
  and it would add a dependency or a custom tree. Segment hashes inside a linear checkpoint
  chain are simpler and give the same detection.
- **Signing every event.** This needs the key on every API host, which is exactly where it
  must not be.
- **Row-level security instead of triggers.** It does not bind the table owner, and owners
  bypass RLS unless it is forced. Triggers with the purge switch are explicit and testable.
- **Cloud-specific immutable ledgers (QLDB and similar).** Vendor lock-in, and QLDB has
  been discontinued. S3 Object Lock is implemented by AWS, MinIO, SeaweedFS, Ceph and
  others.

## Verification

- `tests/integration/test_audit_trail.py`: 11 tests, on Windows with SQLite, on
  PostgreSQL 16 + SeaweedFS, and in CI. They cover:
  - append-only triggers for the owner;
  - modified, missing and reordered events;
  - a truncated chain and a replaced chain caught by the external checkpoints;
  - refusal to sign a broken chain, and catch-up copies;
  - offline and standalone verification of exports;
  - private, never-overwritten signed reports;
  - purge limited to externally kept events;
  - admin command coverage and data-read route coverage;
  - settings validation;
  - a live test where SeaweedFS refuses deletion of a locked checkpoint and a replaced
    database is detected.
- The existing suites were extended:
  - `test_postgres_hardening.py`: the application role cannot truncate, update or delete
    audit tables, disable triggers, or enable the purge switch;
  - `test_server_mode.py`: the owner is refused by the triggers; the preview read is
    audited;
  - `test_rate_limits.py`: the lock-out event, with no raw IP.
- `scripts/check-monitoring.sh`: the new alerts have promtool tests.
- `systemd-analyze verify` passes for the new and changed units.
- Not tested: a real AWS account (the policies follow AWS documentation), and key
  rotation across a long-lived deployment.

## References

- AWS, "Locking objects with Object Lock", Amazon S3 User Guide (COMPLIANCE and GOVERNANCE
  modes, retention, `s3:BypassGovernanceRetention`).
- PostgreSQL documentation, "CREATE TRIGGER", "Trigger Functions", "Row Security Policies"
  (owners bypass RLS), `current_setting(name, missing_ok)`.
- SQLite documentation, "CREATE TRIGGER" and `RAISE(ABORT, ...)`.
- RFC 8032 (Ed25519); RFC 9162 (Certificate Transparency 2.0), as the alternative considered.
- Crosby and Wallach, "Efficient Data Structures for Tamper-Evident Logging", USENIX
  Security 2009.
- NIST SP 800-92, "Guide to Computer Security Log Management".

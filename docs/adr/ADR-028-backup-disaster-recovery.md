# ADR-028: Encrypted backups and disaster recovery

- Status: accepted (2027-01-01)
- Extends: ADR-006 (backup and restore), ADR-014 (server storage backups), ADR-020 (backup encryption), ADR-017 / P8.5 (signed manifests), ADR-024 (object storage), ADR-025 (keys), ADR-027 (operations monitoring)
- Guide and runbook: [docs/operations/backup-and-recovery.md](../operations/backup-and-recovery.md)

## Context

Before this decision, `axiom-admin backup` wrote one consistent, signed archive. It was
encrypted for an offline X25519 key when `AXIOM_BACKUP_RECIPIENT` was set (ADR-020). That
covered the archive but not recovery:

- **Trust.** Restore accepted an unsigned archive, or one signed by any key, and said
  nothing. The only signature was inside the encrypted file, so it could not be checked
  without the private key. A host that held only ciphertext could not tell a good copy from
  a damaged or substituted one.
- **Plaintext.** Verify decrypted next to the archive and restore decrypted inside the
  target. A crash left plaintext behind, on whatever volume held the backups.
- **Encryption by default.** In server mode, `auto` with no recipient wrote an unencrypted
  archive.
- **Overwrite.** A new backup with the same name replaced the old one.
- **Zip contents.** Path traversal was refused, but duplicate names, symbolic links,
  encrypted members and unknown compression were not.
- **Recovery.** There was no retention, no off-site copy, no deletion protection, no check
  of the restored deployment, no audit of backup and restore, and no tested runbook.

Constraints:

- No new dependency. `cryptography` and `boto3` are already used.
- The ADR-020 archive and encryption formats must keep working: they are in use.
- Backup hosts must never hold the decryption key.
- Tests must run without a cloud account.

## Decision

1. **Format unchanged.** The archive stays `axiom-backup` version 1 with the inner
   `manifest.sig.json`. Encryption stays ADR-020 version 1 (X25519, HKDF-SHA256,
   AES-256-GCM STREAM in 64 KiB chunks). New manifest fields are additive and ignored by
   older releases.
2. **A detached archive signature.** `<archive>.sig.json` is an Ed25519 signature by the
   deployment key. Its subject is `backup-archive`. It covers:
   - the archive file name, sha256 and size;
   - the inner manifest's sha256;
   - the encryption key id, the creation time and the schema revision.

   It is checked before anything is decrypted, needs only the public key, and binds the
   ciphertext to the inner manifest: a valid signature cannot be moved onto other
   contents. The inner and outer signatures are independent; both must be valid, and
   both must be by a trusted key.
3. **Restore requires a trusted signature.** Trusted keys are the deployment's own key,
   `AXIOM_SIGNING_TRUSTED_KEYS`, or `--public-key`. Revoked keys are refused. An unsigned
   archive restores only with `--allow-unsigned`, which is reported in the output and
   recorded in the audit log. `verify --require-signature` fails on anything untrusted.
4. **Plaintext stays in a private work directory.** The metadata snapshot and the zip
   before encryption are staged in a new 0700 directory under `AXIOM_BACKUP_WORK_DIR`
   (default: the system temp directory). Encryption writes straight into the destination,
   so only ciphertext reaches it. Verify and restore decrypt into the same kind of
   directory. Every directory is removed on success, failure or SIGTERM. Leftovers of a
   killed run are removed by the next run:
   - POSIX: older than 1 hour, owned by the same user, and its `owner.pid` no longer
     running;
   - Windows: older than 24 hours.
5. **No overwrite.** Each archive is written to a temporary name in the destination
   directory and flushed to disk. It is then linked into place (POSIX `link`, which fails
   if the name exists) or renamed (Windows, which also fails if it exists), and left
   read-only. An existing archive or signature stops the backup with `backup_exists`.
   Given a directory, the archive is named `axiom-backup-<UTC>.zip[.enc]`.
6. **Server mode encrypts.** `AXIOM_BACKUP_ENCRYPTION=auto` refuses to write an
   unencrypted backup in server mode. Only an explicit `off` allows one.
7. **Stricter archive checks.** The zip is refused before anything is written if it has:
   - duplicate names, directories, links or device entries;
   - the encrypted flag, or compression other than STORED or DEFLATE;
   - paths that escape the target;
   - members larger than the manifest says.

   Restore also checks free space.
8. **Recovery manifest.** `manifest.json` gains a `recovery` section with:
   - the signing key id, and the key ids of stored connector secrets and signatures;
   - the worker pools and the deployment kind (database, object store);
   - object count and bytes;
   - the consistency rule;
   - what a restore needs (keys, environment variables).

   It holds no secrets. Row counts per table stay in the existing `counts` field.
9. **Consistency.** Metadata comes from one snapshot:
   - PostgreSQL: one `REPEATABLE READ, READ ONLY` transaction;
   - SQLite: its online backup API.

   The archive holds exactly the objects that snapshot references, re-hashed while they
   are archived. Objects are immutable and content-addressed. Orphan deletion waits at
   least one day (ADR-024), so referenced objects cannot disappear during a run. A
   missing or damaged object fails the backup. Restore writes every object before any
   metadata.
10. **Post-restore check** (`recovery.check_deployment`, also `axiom-admin
    recovery-check`). A restore fails with `restore_check_failed` unless:
    - the schema is at head;
    - there are no foreign-key orphans (derived from the SQLAlchemy metadata, so new
      tables are covered);
    - the audit chain verifies;
    - the row counts equal the manifest;
    - every referenced object exists and matches its checksum (`--objects full`, the
      default; `head` checks presence only).
11. **Retention.** `axiom-admin backup-prune` keeps the 3 newest archives plus one per day
    for 7 days, one per week for 5 weeks and one per month for 12 months. It considers
    only files named `axiom-backup-<UTC>…`, always keeps at least one, deletes only with
    `--confirm`, and removes each archive's signature with it.
12. **Off-site copies** (`AXIOM_BACKUP_S3_*`, `backup --push`, `backup-push`, `backup-list`,
    `backup-pull`, `backup-offsite-check`):
    - The bucket is separate from the application bucket; the same bucket and endpoint
      are refused.
    - Only encrypted archives are copied, each with its signature.
    - Versioning must be on.
    - An existing copy is never replaced.
    - With `AXIOM_BACKUP_S3_LOCK_MODE` and `_LOCK_DAYS`, each object is written under S3
      Object Lock, and the lock is read back after upload (`offsite_unlocked` if it is
      missing).
    - Server-side encryption is required in server mode.
    - Downloads are re-hashed against the recorded sha256 before they are published.

    Example IAM policies give backup hosts write without delete, and drills and recovery
    read-only access.
13. **Operations and audit.**
    - Backup, verify (when it checked contents), off-site push and the post-restore check
      record an `ops_runs` row (tasks `backup`, `backup_verify`, `backup_offsite`).
    - Audit actions, each with operator and host: `admin backup`, `admin backup-verify`,
      `admin restore`, `admin backup-push`, `admin backup-prune`, `admin recovery-check`.
    - New alerts: `AxiomBackupOffsiteFailed` and `AxiomBackupOffsiteTooOld`.
14. **Scheduling and drills.**
    - `deploy/monitoring/systemd/axiom-backup.service` backs up, pushes and prunes
      nightly with `AXIOM_BACKUP_ENCRYPTION=required`.
    - `deploy/backup/axiom-backup-task.ps1` does the same for a Windows local install.
    - `deploy/backup/restore-drill.sh` pulls the newest off-site copy, verifies it,
      restores it into a scratch environment, checks it and prints the time of each step.

## Consequences

- A stolen archive reveals its size, date and key id, nothing else. A damaged, truncated,
  substituted or re-signed archive is refused before use.
- **Breaking:**
  - restore needs a trusted signature (`--public-key` on a machine without the signing
    key);
  - server mode refuses unencrypted backups unless `AXIOM_BACKUP_ENCRYPTION=off`;
  - an existing archive name is an error instead of being overwritten;
  - verify without `--identity` checks the archive signature and reports
    `contents_checked: false` instead of failing with `backup_key_required`. It still fails
    if there is no signature file.
- Archives from before this ADR (no `.sig.json`) still verify and restore when their inner
  signature is trusted. Unsigned archives from before P8.5 need `--allow-unsigned`.
- Recovery needs four things that are kept apart: the archive (off-site), the backup
  identity (offline), the signing public key (published) and `AXIOM_SECRETS_KEY` (key
  escrow, ADR-025).
- Each backup is a full copy; cost grows with data size. There is no point-in-time
  recovery: an RPO below the backup interval needs PostgreSQL WAL archiving by the
  database operator.

## Alternatives considered

- **A version 2 archive format with the signature in a header.** Rejected: it changes a
  format in use, and older releases could no longer read new archives. A sidecar gives the
  same check without a migration.
- **Signing the plaintext only.** Rejected: the signature could not be checked without
  decrypting, so a host holding only ciphertext could not check its copies.
- **Staging in the destination directory.** Rejected: that is usually the least protected
  volume and the one copied off the host.
- **Delegating to restic, Borg or pgBackRest.** Each is a new dependency and covers only
  part of the problem: they do not know the link between metadata and stored objects.
  Recommended alongside Axiom for database point-in-time recovery, not instead.
- **Deletion protection on the backup host.** Rejected as the main control: whoever
  compromises the host can undo it. Object Lock is enforced by the storage service.
- **Secure overwrite before unlink.** Not done: on SSDs and copy-on-write filesystems it
  does not reach the old blocks. Use an encrypted volume for the work directory.

## Verification

- `tests/integration/test_disaster_recovery.py` (13 tests), `test_backup_restore.py`,
  `test_server_storage.py`, `test_ops_signing.py` and `tests/unit/test_backup_retention.py`:
  - on Windows with SQLite;
  - on PostgreSQL 16 + SeaweedFS;
  - in CI on Linux.
- The live drill test: a PostgreSQL + S3 deployment is backed up, pushed under a COMPLIANCE
  lock (deletion then refused by the storage), pulled, verified, restored into a new
  database and object prefix, and checked.
- A manual drill with the released CLI and `deploy/backup/restore-drill.sh` on synthetic
  data (200,000 rows, 16 MB archive):
  - backup and push took 6.8 s;
  - the drill took 13 s (download 5 s, verify 3 s, restore and check 5 s);
  - 5 objects were checked with no problems;
  - the restored dataset versions and artifacts were identical to the source.

  This shows the procedure works. It does not measure your deployment's RTO.

## References

- NIST SP 800-38D (GCM); RFC 5869 (HKDF); RFC 7748 (X25519); RFC 8032 (Ed25519).
- Hoang, Reyhanitabar, Rogaway, Vizár, "Online Authenticated-Encryption and its
  Nonce-Reuse Misuse-Resistance" (STREAM), CRYPTO 2015.
- AWS, "Locking objects with Object Lock" and "Using versioning in S3 buckets", Amazon S3
  User Guide.
- Python `zipfile` documentation (member flags and compression types).
- PostgreSQL documentation, "Transaction Isolation" (REPEATABLE READ snapshots) and
  "Continuous Archiving and Point-in-Time Recovery".

# Backup and disaster recovery

This guide covers how Axiom Data Studio is backed up, copied off-site and restored after
corruption, accidental deletion or the loss of a site. It is written for the operators of a
deployment. Design: [ADR-028](../adr/ADR-028-backup-disaster-recovery.md), building on
ADR-014 (archive format), ADR-017 (signatures), ADR-020 (encryption) and ADR-025 (keys).

**Status.** Restores from encrypted, signed, off-site copies have been tested in the test
environment (PostgreSQL + S3-compatible storage with Object Lock; see §10). That shows the
procedure works. It does not show that *your* deployment can recover: that is true only after
you have run the restore drill (§9) against your own backups and infrastructure, and it
stays true only while you keep running it.

## 1. What a backup contains

One archive, `axiom-backup-<UTC time>.zip.enc`, and a detached signature next to it,
`<archive>.sig.json`.

| Included | How |
| --- | --- |
| All metadata: projects, datasets and their versions, workflows and revisions, runs, results, models, reports, schedules, qualitative coding, decisions, accounts, grants, the audit log, connector definitions with their **encrypted** secrets | one consistent snapshot (§3) as a SQLite file |
| Every stored object the snapshot references: dataset snapshots, run outputs, model bundles, reports | content-addressed files, each checked against its sha256 while archiving |
| `manifest.json` | format, Axiom version, schema revision, row counts per table, sha256 and size of every file |
| `manifest.json` → `recovery` | the key ids a restore needs, worker pools, object count and size, how consistency was achieved, a checklist (`restore_needs`) |
| `manifest.sig.json` | Ed25519 signature over the manifest |

| Not included | Why, and where it comes from |
| --- | --- |
| Keys and secrets (`AXIOM_SECRETS_KEY`, `AXIOM_SIGNING_KEY`, the model signing key, service token, OIDC, database and S3 credentials) | a backup must not carry the keys that protect it. Keep them in your secret manager and in key escrow (`axiom-admin keys-escrow`, [secrets.md](../deployment/secrets.md) §5). |
| Environment configuration (`api.env`, runner units, nginx) | keep it in configuration management. The recovery manifest records the non-secret facts (mode, database type, object store, pools) so a restore can be checked against it. |
| Staging, caches, logs | rebuilt or not needed |
| Objects nothing references (orphans) | not part of any recoverable state |

What `restore_needs` lists, for example:

```json
"restore_needs": [
  "the backup identity (X25519 private key) if the archive is encrypted",
  "trust in signing key 3f9c1a0b5e2d7c44 (AXIOM_SIGNING_KEY, or --public-key)",
  "AXIOM_SECRETS_KEY (or AXIOM_SECRETS_PREVIOUS_KEYS) with key id(s) 8a1b... to use the stored connector secrets",
  "the model signing key (secrets/model_signing_key) to load model bundles"
]
```

## 2. Encryption, signatures and keys

- **Encryption (ADR-020).** The finished archive is encrypted for an X25519 public key,
  using HKDF-SHA256 and AES-256-GCM in 64 KiB authenticated chunks (the STREAM
  construction). Backup hosts hold only the public key (`AXIOM_BACKUP_RECIPIENT`). The
  private key, the "identity", stays offline, so a compromised server cannot read earlier
  backups. A stolen archive reveals its size and date, nothing else: no file names, no
  metadata, no data.
- **Server mode encrypts by default.** `AXIOM_BACKUP_ENCRYPTION=auto` refuses an
  unencrypted backup in server mode; only an explicit `off` allows one. Use `required`
  everywhere you can.
- **Two independent Ed25519 signatures** by the deployment's signing key:
  - `manifest.sig.json` inside covers the manifest, and therefore every file's sha256;
  - `<archive>.sig.json` beside it covers the archive file as stored (sha256, size, name,
    the manifest's sha256). It can be checked without the decryption key, before anything
    is decrypted, on any machine that trusts the public key. The two are bound: the outer
    one names the inner manifest, so contents cannot be swapped under a valid signature.
- **Key custody.**

| Key | Where it lives | If it is lost |
| --- | --- | --- |
| Backup identity (X25519 private key) | offline, in two places (password manager + sealed copy); on a machine only during a drill or recovery | encrypted backups cannot be restored. Create a new pair and take a new backup at once. |
| Backup recipient (public key) | backup hosts (`AXIOM_BACKUP_RECIPIENT`) | nothing; derive it again from the identity |
| Signing key | secret manager (`AXIOM_SIGNING_KEY`) and key escrow | restores still work with `--public-key` (published key) |
| Signing public key | published (`axiom-admin signing-key`) and in the runbook | get it from escrow or any signed report |
| `AXIOM_SECRETS_KEY` | secret manager and key escrow | connector secrets in the backup cannot be decrypted; re-enter them |

Keep the backup identity, the escrow identity and the archives in three different places.
Whoever holds the backups must not also hold the identity.

## 3. Consistency between metadata and stored objects

- **Metadata** comes from one point in time: PostgreSQL through one `REPEATABLE READ, READ
  ONLY` transaction, SQLite through its online backup API. Both are safe while the
  application runs.
- **Objects** are immutable and named by their sha256. The archive holds exactly the objects
  referenced by that snapshot, each re-hashed while archiving. An object written after the
  snapshot is not referenced by it, so it is neither needed nor included.
- **Nothing a snapshot references can disappear during a backup:** objects are never
  modified, and `storage-delete-orphans` deletes only unreferenced objects older than
  `AXIOM_S3_ORPHAN_GRACE_DAYS` (minimum 1 day, default 30). Keep the grace period longer
  than your longest backup run. A referenced object that is missing or damaged fails the
  backup (`backup_blob_missing`, `backup_blob_corrupt`) instead of producing an incomplete
  archive.
- **Restore** writes every object before it writes any metadata, so restored metadata never
  points at missing content. It then checks the result (§8).

## 4. Taking backups

```bash
axiom-admin backup /var/backups/axiom --push    # dated name, encrypted, signed, copied off-site
```

- Given a directory, the archive is named `axiom-backup-<UTC>.zip[.enc]`. Given a file name,
  that name is used.
- **Nothing is ever overwritten.** An existing archive or signature stops the backup
  (`backup_exists`). Archives are published whole (written to a temporary name, flushed,
  then hard-linked or renamed into place) and left read-only.
- **Plaintext never reaches the destination.** The metadata snapshot and the zip before
  encryption live in a private directory (mode 0700) under `AXIOM_BACKUP_WORK_DIR`
  (default: the system temp directory; the systemd unit uses its private `/tmp`). Only
  ciphertext is written next to the archive. The directory is removed when the backup ends,
  also when it fails or is stopped (SIGTERM). Leftovers of a killed run are removed by the
  next run. Removal is an ordinary delete: on SSDs and copy-on-write filesystems the
  freed blocks may remain readable, so keep the work directory on an encrypted volume.
- Every run is recorded for monitoring (`axiom_ops_last_run_*{task="backup"}` and
  `task="backup_offsite"`) and in the audit log (`admin backup`, `admin backup-push`).

### Schedules

**Linux (systemd).** `deploy/monitoring/systemd/axiom-backup.{service,timer}`: nightly at
02:15 UTC, back up and push, then prune (the prune step runs only if the backup succeeded).

```bash
sudo install -m 0644 deploy/monitoring/systemd/axiom-backup.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now axiom-backup.timer
sudo systemctl start axiom-backup && journalctl -u axiom-backup -n 50   # first run, now
```

**Linux (cron)**, if systemd timers are not available:

```cron
15 2 * * * axiom-api  . /etc/axiom/api.env && /opt/axiom/venv/bin/axiom-admin backup /var/backups/axiom --push && /opt/axiom/venv/bin/axiom-admin backup-prune /var/backups/axiom --confirm
```

**More often than nightly.** For a shorter recovery point, add runs, for example every 6 hours
with `OnCalendar=*-*-* 00/6:15:00`. Each run copies every referenced object, so the cost
grows with data size (§6).

**Windows (local mode).** `deploy/backup/axiom-backup-task.ps1` registers a daily scheduled
task that backs up to a directory of your choice and prunes it. Put that directory on another
disk and copy it off the machine (for example with a sync tool to another site).

## 5. Retention and protection from deletion

### Local archives

```bash
axiom-admin backup-prune /var/backups/axiom                 # shows what would be deleted
axiom-admin backup-prune /var/backups/axiom --confirm       # deletes it (audited)
```

- The default keeps the 3 newest, one per day for 7 days, one per week for 5 weeks and one
  per month for 12 months (grandfather-father-son). Change these with `--keep-last`,
  `--keep-daily`, `--keep-weekly` and `--keep-monthly`. At least one archive is always kept.
- Only files named `axiom-backup-<UTC>.zip[.enc]` are considered; anything else in the
  directory is left alone. A deleted archive takes its `.sig.json` with it.
- Run the backup as a dedicated user that owns the directory. No other account should be
  able to write to it.

### Off-site copies

Deletion protection lives in the off-site bucket, not on the host:

- **S3 Object Lock.** With `AXIOM_BACKUP_S3_LOCK_MODE=COMPLIANCE` and
  `AXIOM_BACKUP_S3_LOCK_DAYS=35`, nobody can delete or overwrite a copy for 35 days, not even
  the account owner. GOVERNANCE allows a specially privileged role to override it; use that
  only if you need a break-glass path. Axiom reads the lock back after every upload and fails
  (`offsite_unlocked`) if the bucket did not apply it.
- **Versioning** must be on (required by Object Lock, and checked before every push).
- **Credentials that cannot delete:** `deploy/backup/aws/iam-backup-writer.json` for backup
  hosts, `iam-restore-reader.json` for the drill and for recovery.
- **Expiry** by a lifecycle rule once the lock has ended (`deploy/backup/aws/lifecycle.json`,
  about 13 months).

### Recommended retention

| Copy | Keep | Why |
| --- | --- | --- |
| Local (backup host) | 3 latest + 7 daily + 5 weekly + 12 monthly | fast restores of recent mistakes |
| Off-site, locked | every nightly copy locked for 35 days; expire after about 400 days | survives ransomware, a compromised admin account or the loss of the site for at least a month |
| Before an upgrade | one extra backup, kept until the upgrade is accepted | downgrade migrations are not supported ([postgresql.md](../deployment/postgresql.md) §8) |

Lengthen these if your organisation has legal retention requirements. Axiom does not know
them.

## 6. Recovery objectives

These are targets to plan with. Measure your own figures in the restore drill.

| Objective | Target with the shipped schedule | What sets it |
| --- | --- | --- |
| **RPO** (data you can lose) | ≤ 24 h: nightly backup, alerted at 26 h (`AxiomBackupTooOld`), off-site alerted at 26 h (`AxiomBackupOffsiteTooOld`) | backup frequency. Every 6 h gives ≤ 6 h. Less than that needs PostgreSQL point-in-time recovery (WAL archiving) from your database provider, which Axiom does not ship. |
| **RPO after a site loss** | the newest *off-site* copy, normally ≤ 24 h | the off-site copy succeeding, not only the local backup |
| **RTO** (time to be serving again) | target 4 h for up to about 50 GB of stored objects, given a prepared recovery environment | provisioning the environment, download time, decryption and checksums, restore, and the full object check (§8) |

**Estimating RTO.** Total ≈ provisioning + archive size ÷ download bandwidth + archive size ÷
verify throughput (decrypt + hash, done twice: verify, then restore) + object upload time +
the full object check (reads every object again). The drill (§9) prints the measured seconds
of each step; use them, and repeat the drill when data size changes a lot.

Keep RTO short by having ready in advance: the recovery runbook (§8), the off-site
restore-reader credentials, the signing public key, a way to reach the backup identity, and
infrastructure-as-code for a new database and bucket.

## 7. Checking backups

```bash
# Anywhere, without the private key: checks the archive signature against the file.
axiom-admin verify axiom-backup-20270101T021500Z.zip.enc --require-signature --public-key <key>

# With the private key (drill or recovery machine only): everything.
axiom-admin verify axiom-backup-20270101T021500Z.zip.enc --identity backup-identity.key \
    --require-signature --public-key <key>
```

- Without `--identity`, verify checks only the outer signature over the ciphertext and
  reports `"contents_checked": false`.
- With it, the archive is decrypted into a private directory under `AXIOM_BACKUP_WORK_DIR`
  (never next to the archive). Every member, size and checksum is checked, both signatures
  must agree, and the copy is removed.
- `--require-signature` exits 1 unless every signature present is by a trusted key: this
  deployment's key, `AXIOM_SIGNING_TRUSTED_KEYS`, or `--public-key`.
- Exit codes: 0 ok, 1 damaged, tampered or untrusted, 2 unusable input.

## 8. Restore runbook

Restore always goes into a **clean environment**: an empty directory, and in server mode an
empty database and a bucket or prefix of its own. It never overwrites a running deployment.

### 8.1 Decide

1. **What happened?** Corruption or accidental deletion: choose the newest backup from
   before the event (`axiom-admin backup-list`, or the local directory). Site loss or
   suspected compromise: use an off-site copy, and rebuild the hosts and rotate credentials
   first ([secrets.md](../deployment/secrets.md) §6).
2. **Freeze the damaged deployment.** Stop the API and runners. Keep their database and
   bucket as evidence; do not restore over them.
3. Record the incident time, the chosen archive and its `created_at`: that is the data loss.

### 8.2 Prepare the recovery environment

1. Hosts installed from the same Axiom release as the backup, or a later one. Restore brings
   older schemas forward; a backup from a *newer* release cannot be restored.
2. **Server mode:** a new, empty PostgreSQL database with roles from
   `deploy/postgres/provision.sql`, and a new bucket (or prefix) following
   [object-storage.md](../deployment/object-storage.md).
3. The environment file with **new** credentials, plus the *same* `AXIOM_SECRETS_KEY` and
   `AXIOM_SIGNING_KEY` (from the secret manager or key escrow: `axiom-admin keys-recover`).
   With a different signing key, pass the old public key with `--public-key`.
4. The backup identity, brought from offline storage onto this machine only for the restore.

### 8.3 Fetch and verify

```bash
axiom-admin backup-list                                       # off-site archives, newest first
axiom-admin backup-pull axiom-backup-20270101T021500Z.zip.enc /srv/recovery/archives
axiom-admin verify /srv/recovery/archives/axiom-backup-20270101T021500Z.zip.enc \
    --identity /media/offline/backup-identity.key --require-signature --public-key <key>
```

`backup-pull` re-hashes the download against the stored checksum and never replaces a local
file. Stop if verify does not exit 0: a signature failure is a security incident, not a
retry.

### 8.4 Restore

```bash
# Server mode: environment with AXIOM_DATABASE_URL / AXIOM_DATABASE_MIGRATION_URL for the
# EMPTY database, AXIOM_S3_* for the new bucket, the keys from 8.2.
set -a; . /etc/axiom/api.env; set +a
axiom-admin restore /srv/recovery/archives/axiom-backup-20270101T021500Z.zip.enc \
    --home /var/lib/axiom --identity /media/offline/backup-identity.key --public-key <key>
```

```powershell
# Local mode (Windows)
.venv\Scripts\axiom-admin restore D:\backups\axiom-backup-20270101T021500Z.zip.enc `
    --home D:\axiom-restored --identity E:\offline\backup-identity.key --public-key <key>
```

What restore does, in order. Any failure stops it with nothing applied to the database:

1. refuses a non-empty directory or database;
2. checks the archive signature against the file, **before decrypting anything**;
3. checks free space, then decrypts inside the (empty) target, in a private directory;
4. checks every member: no duplicate names, links, directories, devices, encrypted members,
   unexpected names or paths outside the target. Then every size and sha256, the manifest
   signature (which must be by a trusted key), and that both signatures describe the same
   backup;
5. checks the metadata file's integrity, and that every referenced object is in the archive;
6. stores every object (uploading it to the object store), then writes all metadata in one
   transaction, brings the schema to this release and re-applies database grants;
7. **checks the restored deployment** (below) and records `admin restore` in its audit log.

`--allow-unsigned` accepts archives made before signatures existed (P8.5), or signed by a
key you cannot obtain. It is recorded in the audit event (`signature_trusted: False`). Use it
only when you have another reason to trust the file.

### 8.5 Check the result

Restore prints `verification` and exits 1 if anything is wrong. Do not use a restore that
failed its checks; find the cause and restore again into a new empty target. The same checks
can be run at any time:

```bash
axiom-admin recovery-check --objects full     # or head (stored checksums), none
```

| Check | Detail |
| --- | --- |
| schema | at this release's revision |
| row counts | equal to the backup manifest's, per table (projects, datasets, dataset versions, workflows, runs, results, models, reports, ...) |
| foreign keys | every reference resolves; orphans reported per constraint |
| audit chain | the hash chain verifies (the restore event continues it) |
| objects | `full`: every object is read back from storage and hashed; `head`: the stored sha256 and size are compared |

### 8.6 Return to service

1. Start the API and one runner: `/api/v1/ready` must report every dependency up.
2. Spot-check a few projects in the UI: datasets preview, a workflow run, a report.
3. Re-enter connector secrets if `restore_needs` listed a secrets key you could not provide.
4. Point DNS or the proxy at the recovered deployment; start the other runners.
5. Take a new backup at once and push it off-site (the new environment has its own chain).
6. Remove the backup identity from the recovery machine.
7. Write the incident record: archive, `created_at`, data lost, time to recover. Compare the
   time with your RTO.

## 9. Restore drill

A backup is only known to work once it has been restored. Run a drill at least monthly,
after every Axiom upgrade and after any change to storage or keys:

```bash
DRILL_DIR=/srv/drill/$(date +%F) \
DRILL_PUBLIC_KEY=<axiom-admin signing-key on production> \
AXIOM_BACKUP_IDENTITY_FILE=/media/offline/backup-identity.key \
AXIOM_BACKUP_S3_BUCKET=... AXIOM_BACKUP_S3_ACCESS_KEY_ID=<restore-reader> ... \
AXIOM_DATABASE_URL=<empty scratch database> AXIOM_S3_BUCKET=<scratch bucket> ... \
sh deploy/backup/restore-drill.sh
```

It pulls the newest off-site copy, verifies it, restores it with the full object check and
prints the seconds for each step. It exits non-zero if anything failed. Keep its output with
the date; it is your evidence that recovery works and your measured RTO. Drop the scratch
database and bucket afterwards. The drill never touches production: give it a scratch
database, scratch storage and read-only off-site credentials.

## 10. What has been tested

In this repository's test suite (`tests/integration/test_disaster_recovery.py`,
`test_backup_restore.py`, `test_server_storage.py`, `tests/unit/test_backup_retention.py`),
on Windows with SQLite, on PostgreSQL + SeaweedFS, and in CI on Linux:

- a stolen archive contains no readable names, metadata or data;
- a flipped byte is refused by the archive signature before decryption, and by authenticated
  decryption when the signature file is missing;
- swapped signatures, signatures by other keys, signatures naming another manifest, and
  unsigned archives are refused (unsigned ones accepted only with `--allow-unsigned`);
  pre-ADR-028 archives (inner signature only) still restore;
- duplicate, linked and encrypted zip members are refused, and nothing is written;
- archives are never overwritten, plaintext staging is private, never at the destination,
  and removed (including leftovers of killed runs);
- restored deployments pass the checks in §8.5, and the checks find deleted objects,
  altered objects and broken references;
- backup, verify, restore, push and prune are audited; a failed backup is recorded;
- off-site copies: only encrypted archives, never replaced, lock and encryption read back,
  damaged downloads never published;
- **a clean-environment drill:** PostgreSQL + S3 source → encrypted backup → pushed to a
  separate bucket under COMPLIANCE Object Lock (deletion then refused by the storage) →
  listed and pulled on the "recovery side" → verified with the identity → restored into a new
  database and object prefix → checks pass → the restored API serves the same data.

The same procedure was also run by hand with the command-line tools and
`deploy/backup/restore-drill.sh`:

- Source: a local-mode production workspace with a synthetic 200,000-row dataset.
- Backup: 16 MB encrypted archive, pushed to a SeaweedFS bucket under a COMPLIANCE lock, in
  6.8 s.
- Drill: on the recovery side, with only the off-site reader settings, the identity and the
  signing public key:
  - pulled in 5 s;
  - verified with `--require-signature` in 3 s;
  - restored and fully checked in 5 s;
  - 13 s in total, 5 objects checked, no problems.
- Result: the restored dataset versions and artifacts were identical to the source, and the
  work directory was empty afterwards.

These are the figures of a small test, not an RTO for your deployment.

Not tested here: AWS S3 itself (the policies in `deploy/backup/aws/` follow AWS
documentation), a cross-region or cross-provider copy, restores of large data volumes, and
your own hosts.

## 11. Compatibility

- The archive format is unchanged (`axiom-backup` version 1; ADR-020 encryption version 1).
  New manifest fields are ignored by older releases.
- Archives from before ADR-028 have no `.sig.json`. They verify and restore when their inner
  signature is trusted.
- Archives from before P8.5 are unsigned and restore only with `--allow-unsigned`.
- **Changed behaviour:**
  - restore requires a trusted signature;
  - server mode refuses unencrypted backups unless `AXIOM_BACKUP_ENCRYPTION=off`;
  - an existing archive is never overwritten;
  - verify without `--identity` checks the archive signature instead of failing with
    `backup_key_required` (it still fails when the archive has no signature file).

## 12. Error codes

| Code | Meaning |
| --- | --- |
| `backup_exists` | the archive or its signature already exists; choose a new name or a directory |
| `backup_encryption_required` | set `AXIOM_BACKUP_RECIPIENT` (required mode, or server mode) |
| `backup_corrupt` | the file does not match its signature, or a member its checksum: damaged or tampered |
| `backup_signature_invalid` | a signature is malformed, forged or describes another backup |
| `backup_signature_required` | not signed by a trusted key: configure the key, pass `--public-key`, or knowingly `--allow-unsigned` |
| `backup_unsafe` | unexpected or dangerous archive members |
| `backup_key_required` / `backup_wrong_key` | give the right `--identity` |
| `restore_target_not_empty` | restore only into an empty directory and database |
| `restore_no_space` | not enough free space at the target |
| `restore_check_failed` | the restored deployment failed its checks; do not use it |
| `offsite_unencrypted` | only encrypted archives are copied off-site |
| `offsite_unsafe` | the off-site bucket lacks versioning or Object Lock |
| `offsite_unlocked` | the bucket did not apply the requested lock |
| `offsite_exists` | that copy already exists off-site (never replaced) |
| `offsite_corrupt` | an upload or download does not match its checksum |

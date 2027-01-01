# Audit trail and tamper evidence (ADR-029)

This guide is for the people who run an Axiom server: what is recorded, how tampering is detected, and what the design cannot protect against. Decision record: [ADR-029](../adr/ADR-029-audit-tamper-evidence.md).

## 1. What is recorded

Every event has: `seq` (its position), `at` (UTC), `user_id` (or null), `action`, `outcome` (`ok`, `failed`, `denied`, `partial`), `status` (HTTP-like code), `project_id` (or null), `target` (ids, at most 30 values), `request_id`, `prev_hash` and `hash`.

| Source | Events | Mode |
| --- | --- | --- |
| Sign-in | `sign_in` (ok and failed), `sign_in_lockout` (the client address pseudonymised as `addr-<hash>`), `sign_out`, `account_created`, `admin_grant` (granted or denied) | server |
| Every refused request | the route key (`POST /projects/{project_id}/...`), `denied`, 401 or 403, the path ids | server |
| Every change | every request that is not a GET, with its outcome and status | server |
| Downloads | every GET whose response is not JSON (artifacts, exports, reports) | server |
| Row data and document text | `DATA_READ_ROUTES`: dataset-version preview, profile and scatter, node-run output preview, a document, its annotations | server |
| Audit reads | every read of an audit endpoint | server |
| `axiom-admin` and `axiom-migrate` | every command that changes state or checks evidence (`admin <command>`), with the operating-system user and host in `target`. A refused account command is recorded as `denied` | both |

`tests/integration/test_audit_trail.py::test_every_admin_command_is_read_only_or_audited` fails when an `axiom-admin` command is added without being classified as read-only or audited.

**Never recorded:** request or response bodies, data values, cookies, session or API tokens, passwords, keys, connection strings, e-mail addresses, raw client IP addresses. Target values whose key looks sensitive (`password`, `secret`, `token`, `signature`, `api_key`, ...) are masked, keys are cut to 60 characters and values to 100.

**Not recorded (known gaps):**
- Local mode records only the CLI events: it has one user and no accounts.
- Plain metadata reads (project lists, schemas, analysis results). Aggregated results are not row data.
- Failed service-token checks (401) and per-user rate-limit refusals (429), which are counted in metrics (`axiom_auth_failures_total`, `axiom_rate_limited_total`) instead.
- Actions the runner and scheduler take on their own (job start and finish). They are recorded in `job_runs` and the logs, and the request that queued them is audited.
- Writes are best effort: if the audit insert fails after the change has committed, the change stands, `axiom_audit_write_failures_total` counts it and `AxiomAuditWriteFailures` fires.

## 2. How integrity is checked

Three layers, each catching what the one before cannot.

1. **Hash chain** (`audit_events`). `hash = sha256(prev_hash + "\n" + canonical_json(fields))`, where canonical JSON has sorted keys and no spaces. The first event links to 64 zeros. Writers are serialised (a PostgreSQL advisory lock, or SQLite `BEGIN IMMEDIATE`), so the order is total. Editing an event changes its hash (`modified`); removing one breaks the next link (`broken_link`, `missing`); moving one breaks two links.
2. **Append-only tables.** Triggers refuse `UPDATE`, `DELETE` and `TRUNCATE` on `audit_events` and `audit_checkpoints`, even for the table owner. The PostgreSQL application role has only `SELECT` and `INSERT` on them; the worker role has no access. The only allowed delete is the retention purge (section 7).
3. **Signed checkpoints, copied out.** `axiom-admin audit-checkpoint` (hourly) signs a statement with a key of its own, `AXIOM_AUDIT_SIGNING_KEY`: checkpoint number, newest event seq and hash, the segment of events since the previous checkpoint (name, first and last seq, count, sha256, bytes), and the sha256 of the previous checkpoint. It then copies the checkpoint and the segment to a separate bucket under S3 Object Lock.

A chain alone proves nothing against someone who can rewrite the whole table and recompute every hash, or cut off its newest part. The checkpoints catch that: the rewritten events no longer have the hashes signed at checkpoint positions (`history_rewritten`), a shortened chain ends before the newest checkpoint (`truncated`), and deleted checkpoints are still in the bucket (`checkpoint_deleted`). Forging a checkpoint needs the audit key.

## 3. Trust boundaries

| Who | Can | Detected by |
| --- | --- | --- |
| A user, through the API | nothing: there is no audit write or delete endpoint | n/a |
| A runner or job | nothing: the worker role cannot read or write audit tables | n/a |
| Someone with the application database role | insert forged *new* events (they are chained, attributable to the role, and appear in order) | review of events; cannot alter old ones |
| The database owner (or a PostgreSQL superuser) | disable the triggers and rewrite, reorder or delete events or checkpoints | `audit-verify`: chain errors; with checkpoints, `history_rewritten`, `truncated`, `checkpoint_deleted` |
| The same, plus removal of the newest events since the last checkpoint | delete or change up to one checkpoint interval of events | **not detected** until the next checkpoint, and not at all if they also stop the checkpoint job (then `AxiomAuditCheckpointTooOld` fires) |
| Whoever holds `AXIOM_AUDIT_SIGNING_KEY` *and* the database | sign a rewritten history from that point on | only by comparison with the external copies made before, which are locked |
| Whoever can delete locked objects in the audit bucket | nothing before the lock expires, in COMPLIANCE mode (not even the account root user). In GOVERNANCE mode, a principal with `s3:BypassGovernanceRetention` can | the object is missing from the bucket listing |
| A fully privileged operator who controls the database, the audit key, the bucket account and the monitoring | anything, undetectably | **nothing inside the system.** Only copies held by someone else (auditor exports, a second bucket in another organisation) can show it |

**Hash-chain integrity is not protection against a fully privileged infrastructure operator.** The chain shows that the history the database holds is internally consistent. Signed checkpoints under Object Lock show that it matches what was recorded before, *provided* the audit key and the bucket are controlled by people other than the database administrators. Keep them apart:
- run `audit-checkpoint` on an operations host, not on API or runner hosts, with `/etc/axiom/audit.env` root-only;
- create the audit bucket in a different account (or provider) from the database, with COMPLIANCE mode, administered by a different person;
- give auditors `AXIOM_AUDIT_TRUSTED_KEYS` and read-only bucket credentials, so they can verify without the operators.

On a single-machine install, root on that machine can read the audit key. The external locked copy is then the only protection of history older than the last checkpoint.

## 4. Formats

In the bucket (and in an export directory):

```
checkpoints/0000000001.json          # the signed envelope, canonical JSON, at most 64 KiB
segments/000000000001-000000000120.jsonl
```

- A segment holds one event per line: `{"seq","at","user_id","action","outcome","status","project_id","target","request_id","prev_hash","hash"}`, serialised as `json.dumps(record, sort_keys=True, separators=(",", ":"))`.
- A checkpoint is an `axiom-signature/1` envelope (Ed25519, key id = first 16 hex characters of the public key's sha256) whose statement has `subject: "audit-checkpoint"`.
- Nothing in the bucket is ever overwritten: an existing name is refused (`offsite_exists`), and the lock and checksum are read back after every write.

## 5. Setup (server mode)

1. **Key.** `axiom-admin keygen signing` on the operations host. Put the private seed in `/etc/axiom/audit.env` as `AXIOM_AUDIT_SIGNING_KEY` (root:root 0600). It must differ from `AXIOM_SIGNING_KEY`; settings validation refuses the same key. Publish the public key as `AXIOM_AUDIT_TRUSTED_KEYS` to everyone who verifies.
2. **Bucket.** Create a versioned bucket with Object Lock enabled at creation, using [`deploy/audit/aws/`](../../deploy/audit/): `object-lock.json`, `bucket-policy.json`, `lifecycle.json`. The application bucket and the backup bucket are refused. Set `AXIOM_AUDIT_S3_BUCKET`, `_PREFIX`, `_REGION` or `_ENDPOINT`, `_SSE`, `_LOCK_MODE` and `_LOCK_DAYS` (server mode requires SSE and a lock).
3. **Credentials.** The checkpoint host gets `iam-audit-writer.json` (put, read back, list; every delete and bucket change denied). Verifiers get `iam-audit-reader.json`.
4. **Schedules.** `deploy/monitoring/systemd/axiom-audit-checkpoint.{service,timer}` (hourly) and `axiom-audit-verify.{service,timer}` (daily, with `--segments`). Verification reads optional `/etc/axiom/audit-verify.env` with the trusted keys and reader credentials, never the signing key.
5. **Alerts.** `AxiomAuditChainBroken`, `AxiomAuditCheckpointFailed`, `AxiomAuditCheckpointTooOld`, `AxiomAuditCheckpointNeverRun`, `AxiomAuditVerifyStale`, `AxiomAuditVerifyNeverRun`, `AxiomAuditWriteFailures` ([observability.md](observability.md)). Both commands record every run, including failures, in `ops_runs`.
6. **First run.** `axiom-admin audit-checkpoint`, then `axiom-admin audit-verify --segments`. Expect `"ok": true`, `checkpoints.external` equal to `checkpoints.database`, and no warnings.

An existing deployment upgrades with `axiom-migrate` (revision `0019_audit_checkpoints`: a new table and triggers, no data changed). Its existing chain is covered from the first checkpoint on.

## 6. Verification

```
axiom-admin audit-verify                         # chain, database checkpoints, external listing
axiom-admin audit-verify --segments              # also download every external segment
axiom-admin audit-verify --report report.json    # also write a signed report (needs the audit key)
axiom-admin audit-export /secure/axiom-audit-2027-01   # from the bucket; --from-database otherwise
axiom-admin audit-verify --archive DIR --public-key KEY     # no database
python scripts/audit_verify_standalone.py DIR --public-key KEY   # only `cryptography`, no Axiom code
```

Exit codes: 0 verified, 1 a check failed, 2 unusable input or configuration. Output is JSON with `ok`, `events`, `first_seq`, `last_seq`, `first_bad_seq`, `checkpoints` (database, external, latest, events since the latest), `problems` (up to 100, each with `kind`, `seq`, `detail`) and `warnings`.

| Problem kind | Meaning |
| --- | --- |
| `modified` | an event's fields no longer match its hash |
| `broken_link` | an event's `prev_hash` is not the previous event's hash (an event removed, inserted or moved) |
| `missing`, `missing_start` | a gap in `seq`, or the chain does not start at the genesis or a trusted checkpoint |
| `history_rewritten` | an event at a checkpoint position has a different hash from the signed one |
| `truncated` | the chain ends before the newest checkpoint's event |
| `checkpoint_invalid`, `checkpoint_untrusted` | a bad signature or statement, or a key not in the trusted set |
| `checkpoint_missing`, `checkpoint_mismatch` | a gap in checkpoint numbers, or the database and external copies differ |
| `checkpoint_deleted` | a checkpoint in the bucket is missing from the database |
| `segment_corrupt`, `segment_missing` | an external segment does not match its signed sha256 or the database, or is absent |

Warnings (not failures): checkpoints not yet copied out, and clock regressions between consecutive events. `audit-checkpoint` also warns in server mode when no external destination is configured.

A **restore from backup** rolls the database back past newer checkpoints, which shows up as `truncated` or `checkpoint_deleted`. That is correct: the events after the backup are gone from the database, and the bucket still holds them. Record the restore in the incident log and export the bucket's copy before purging anything.

Exports and signed reports are created with owner-only permissions (0600) in a directory or file that must not exist yet; they are never overwritten. They contain user ids and resource ids, not data values: store them as confidential records.

## 7. Retention and archival

- Default: events stay in the database forever (`AXIOM_AUDIT_RETENTION_DAYS=0`).
- `axiom-admin audit-purge --older-than-days N` (N ≥ 30) shows what would be removed; `--confirm` removes it. It removes only events up to the newest checkpoint that is older than N days, has a trusted signature, and whose checkpoint *and* segment are present in the external bucket. It needs the database owner's connection, and records an `admin audit-purge` event.
- After a purge, verification starts at that checkpoint: the first remaining event must link to the checkpoint's signed hash.
- The bucket is the archive. Its lifecycle rule (`deploy/audit/aws/lifecycle.json`, about seven years) and lock period decide how long the external copy lasts: set them to your own record-keeping rules.

## 8. Key rotation and compromise

- **Rotate:** create a new key, add its public key to `AXIOM_AUDIT_TRUSTED_KEYS` everywhere (keep the old one), then switch `AXIOM_AUDIT_SIGNING_KEY`. The chain of checkpoints continues; each one verifies with the key that signed it.
- **Compromised audit key:** add its key id to `AXIOM_SIGNING_REVOKED_KEYS` and remove it from the trusted keys. Checkpoints it signed then report `checkpoint_untrusted`. Re-establish trust by exporting the bucket and comparing it with an auditor's earlier export; checkpoints made before the compromise remain locked in the bucket.
- **Compromised bucket writer credentials:** they cannot delete or replace locked objects, but they can add objects with names not yet used. Rotate them; `audit-verify` rejects anything not signed by a trusted key.

## 9. Runbooks

- `AxiomAuditChainBroken`, `AxiomAuditCheckpointFailed`: [observability.md](observability.md#axiomauditchainbroken).
- Suspected tampering: do not purge; back up the database as it is; `audit-export` from the bucket to a separate machine and run `scripts/audit_verify_standalone.py` there; compare `audit-verify --report` output from before and after.

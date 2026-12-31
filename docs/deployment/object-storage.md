# Object storage hardening (ADR-024)

For operators running Axiom in server mode with `AXIOM_S3_BUCKET`. The bucket holds the
durable copy of every uploaded dataset, snapshot, workflow output, model file and report
that Axiom stores (the workspace's `blobs/` folder is only a cache). Encrypted backup archives
are files you place yourself (ADR-020); keep them in a separate bucket or location with
its own credentials.

Example files are in [deploy/s3/](../../deploy/s3/). Replace the placeholders
(`AXIOM_BUCKET`, `AXIOM_PREFIX`, `REGION`, `111122223333`, `AXIOM_KEY_ID`, role names) before
use. `tests/unit/test_s3_examples.py` checks that they parse and contain no real account
numbers.

## What Axiom does, and what it cannot do for you

| Control | Axiom | You (the provider's configuration) |
| --- | --- | --- |
| TLS | https with certificate verification only (`AXIOM_S3_CA_FILE` for a private CA); plain http is refused, except to `127.0.0.1` with `AXIOM_S3_ALLOW_LOOPBACK_HTTP=1` (tests) | Bucket policy denying non-TLS requests |
| Encryption at rest | `AXIOM_S3_SSE=AES256` or `aws:kms` is sent with every upload and **must be confirmed** in the response (and the key, if `AXIOM_S3_KMS_KEY_ID` is an ARN); content stored without it is uploaded again when reused | Bucket default encryption, a policy denying unencrypted uploads, the KMS key policy |
| Private bucket | Never sends ACLs. At start-up it checks: anonymous list and read refused; no public ACL grants; policy not public; (strict) public access block on | Block public access, object ownership `BucketOwnerEnforced`, no public policy |
| Versioning | `AXIOM_S3_VERSIONING=required` refuses to start unless versioning is `Enabled` | Turn versioning on; a lifecycle rule for old versions |
| Integrity | Every upload carries its SHA-256 as an S3 checksum (the server rejects a mismatch) and as metadata; every download is hashed again before use | — |
| Partial uploads | One PUT per object (nothing partial is ever visible); metadata is written only after the upload succeeds; a failed upload leaves no metadata and the import can be retried | Lifecycle rule aborting stray multipart uploads |
| Deletion | Only `axiom-admin storage-delete-orphans --confirm`: unreferenced objects older than the grace period, re-checked one by one, undone when versioned, audited | Versioning + `NoncurrentVersionExpiration`; optionally Object Lock |
| Who can read | No presigned URLs. Browsers download through the API, which checks project membership on every request and audits downloads; job processes can open only their own project's content (`ProjectScopedStore`) | Credentials limited to the bucket (and prefix); a bucket policy naming the only principals allowed |
| Logs | Errors carry an operation and the provider's error code only; the AWS SDK's loggers are held at WARNING (at DEBUG they print signed URLs and headers) | Do not log S3 request URLs at a proxy in front of the store |

### Per-project and per-pool isolation in the bucket

Object keys are content addresses (`<prefix>blobs/sha256/<2>/<62>`): identical content is
stored once even when two projects import it. So **the bucket cannot separate projects**,
and an S3 credential that can read one project's content can read every project's. Project
isolation is enforced by Axiom: the API (membership, per request) and the job runner (a job
sees only its project's artifacts). Worker pools (ADR-017) share the same credentials.

If a pool runs on hardware you trust less, give it its own Axiom deployment, with its own
bucket and credentials. Separate key namespaces per project would need a change to the
storage layout, with a migration of existing objects. That is not done.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `AXIOM_S3_SSE` | — (**required in server mode**) | `AES256` (SSE-S3), `aws:kms` (SSE-KMS), or `none` (only if the provider encrypts by other means, e.g. encrypted disks) |
| `AXIOM_S3_KMS_KEY_ID` | — | Key for `aws:kms` (ARN, key id or alias); only with `aws:kms`. Give the ARN so Axiom can check that each upload used it |
| `AXIOM_S3_CHECKS` | `auto` | `auto`: refuse to start on anything unsafe, warn on what the provider cannot report. `strict`: refuse on both |
| `AXIOM_S3_VERSIONING` | `off` | `required`: refuse to start unless bucket versioning is enabled |
| `AXIOM_S3_ORPHAN_GRACE_DAYS` | `30` | Unreferenced objects younger than this are never deleted; reused objects older than half of it are uploaded again |
| `AXIOM_S3_ALLOW_LOOPBACK_HTTP` | off | `1`: allow `http://127.0.0.1` (test services only) |
| `AXIOM_S3_CA_FILE` | — | PEM bundle for a private certificate authority |

Unchanged from ADR-014: `AXIOM_S3_BUCKET`, `AXIOM_S3_PREFIX`, `AXIOM_S3_ENDPOINT`,
`AXIOM_S3_REGION`, `AXIOM_S3_ACCESS_KEY_ID`, `AXIOM_S3_SECRET_ACCESS_KEY` (or the AWS SDK's
usual credential chain: instance roles, `AWS_PROFILE`, web identity).

## Commands

```bash
uv run axiom-admin storage-check                            # exit 1 on a problem
uv run axiom-admin storage-check --other-bucket some-other-bucket   # must answer "denied"
uv run axiom-admin storage-orphans                          # count unreferenced objects
uv run axiom-admin storage-delete-orphans                   # dry run: what would go
uv run axiom-admin storage-delete-orphans --confirm         # delete (audited)
```

`storage-delete-orphans` needs credentials that may delete. Run it with the
maintenance identity (`deploy/s3/aws/iam-maintenance.json`), not the app's. The API and
runners never delete, and their policy (`iam-app.json`) does not let them. The command
reports `deleted`, `skipped` (referenced or uploaded again before its turn), `restored`
(deleted, then undone because it became referenced or was uploaded again), `failed` (with the
provider's error codes) and `lost`. `lost` can only happen in an unversioned bucket: content
deleted in the same moment it was imported again. Re-import that dataset. The command exits
1 if anything failed or was lost.

## AWS S3

```bash
B=your-axiom-bucket
aws s3api put-public-access-block --bucket $B \
  --public-access-block-configuration file://deploy/s3/aws/public-access-block.json
aws s3api put-bucket-ownership-controls --bucket $B \
  --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'
aws s3api put-bucket-versioning --bucket $B --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket $B \
  --server-side-encryption-configuration file://deploy/s3/aws/default-encryption.json
aws s3api put-bucket-lifecycle-configuration --bucket $B \
  --lifecycle-configuration file://deploy/s3/aws/lifecycle.json
aws s3api put-bucket-policy --bucket $B --policy file://deploy/s3/aws/bucket-policy.json
```

* **Bucket policy** ([bucket-policy.json](../../deploy/s3/aws/bucket-policy.json)) denies:
  plain http, TLS below 1.2, uploads without SSE-KMS or with another key, and every ACL
  change. Object reads, writes and deletes are allowed only for the listed roles. Keep a
  break-glass role in that list, or you can lock yourself out of the objects.
  For SSE-S3 instead of KMS, change `aws:kms` to `AES256` in `DenyUploadsWithoutKms`, and
  remove `DenyUploadsWithAnotherKey` and the `kms:` statements.
* **IAM.** [iam-app.json](../../deploy/s3/aws/iam-app.json) is for the API and runners: get
  and put under the prefix, list the prefix, and read the bucket settings for the start-up
  checks. It cannot delete or change ACLs, and it names no other bucket, so it cannot
  reach one. [iam-maintenance.json](../../deploy/s3/aws/iam-maintenance.json) is for
  `storage-delete-orphans` and `restore`; it adds delete and list-versions.
* **KMS.** The key policy must allow both roles `kms:GenerateDataKey` and `kms:Decrypt`.
  Bucket Keys (`BucketKeyEnabled`) reduce KMS requests.
* **Lifecycle** ([lifecycle.json](../../deploy/s3/aws/lifecycle.json)) aborts multipart
  uploads after 1 day (Axiom does not use them, but other tools might), expires deleted
  versions after 30 days, and removes expired delete markers. Your recovery window for
  deletions is the `NoncurrentDays` value.
* **Object Lock** (optional; it needs versioning): with a default retention, versions
  cannot be removed before the retention ends. In compliance mode nobody can remove them;
  in governance mode only principals with `s3:BypassGovernanceRetention` can. That includes
  `storage-delete-orphans`, which only adds delete markers. Axiom reports the bucket's lock
  setting in `storage-check`.

## MinIO and other S3-compatible providers

Providers differ. Many have no bucket-level public access block, policy status, ownership
controls or KMS. Axiom reports what a provider cannot tell it as `unverified`, never as safe:
it warns in `auto` mode and refuses to start in `strict`. Before you go live, run
`axiom-admin storage-check` against your provider and read every line.

**MinIO** (the community edition was archived in 2026; these are for existing or commercial
installations; check each command against your version's documentation):

```bash
mc alias set axiom https://minio.example.org ADMIN_ACCESS_KEY ADMIN_SECRET
mc mb --with-versioning axiom/your-axiom-bucket       # or: mc version enable axiom/your-axiom-bucket
mc anonymous set none axiom/your-axiom-bucket         # no anonymous access
mc encrypt set sse-s3 axiom/your-axiom-bucket         # needs a KMS (KES) or MINIO_KMS_SECRET_KEY
mc ilm rule add --noncurrent-expire-days 30 axiom/your-axiom-bucket
mc admin policy create axiom axiom-app deploy/s3/minio/policy-app.json
mc admin policy create axiom axiom-maintenance deploy/s3/minio/policy-maintenance.json
mc admin user add axiom axiom-app 'A-LONG-RANDOM-SECRET'
mc admin policy attach axiom axiom-app --user axiom-app
```

* SSE-S3 on MinIO needs a configured KMS. Without one, uploads requesting `AES256` fail, and
  Axiom refuses to store content it cannot have encrypted. `aws:kms` with a key name works
  through KES.
* Without the bucket-level calls AWS has, `storage-check` shows `public_access_block` and
  possibly `acls_disabled` as `unverified`. The anonymous list and read probes still show
  whether the bucket is actually public.

**SeaweedFS** (the test service in `deploy/test/compose.yaml`):

* SSE-S3 needs a key-encryption key (`WEED_S3_SSE_KEK`, 64 hex characters, or
  `s3.sse.kek`). Without one, `AES256` uploads are refused. Keep that key secret and backed
  up: losing it loses the data. The test value in the compose file is public.
* Identities in `s3.json` can be scoped per bucket (`"Read:bucket"`, `"Write:bucket"`,
  `"List:bucket"`). Give Axiom's identity only its own bucket. `Admin` would let it reach
  every bucket.
* There is no public access block or policy-status API, and no default-encryption
  configuration (probed on 4.59). Anonymous access was refused, versioning and delete
  markers worked, and a wrong SHA-256 checksum was rejected (`BadDigest`).

**Others** (Ceph RGW, Cloudflare R2, Backblaze B2, Wasabi, Google Cloud Storage
interoperability, Azure gateways): check whether they confirm `x-amz-server-side-encryption`
in the PUT response. Some encrypt everything but do not echo the header; for those set
`AXIOM_S3_SSE=none` and record why. Also check whether SHA-256 checksums are accepted,
whether versioning and delete markers behave as on AWS, and whether credentials can be
limited to one bucket. If credentials cannot be limited to one bucket, give Axiom its own
account with the provider.

## Deployment and rollback

1. Configure the bucket as above, then set `AXIOM_S3_SSE` (now required in server mode).
   Set `AXIOM_S3_VERSIONING=required` once versioning is on.
2. Run `uv run axiom-admin storage-check --other-bucket <a bucket it must not reach>`.
3. Restart the API and runners. Start-up fails with `object_store_unsafe` if the bucket is
   exposed. The message lists every failed check.
4. Content stored before encryption was configured is re-encrypted whenever it is reused.
   To encrypt everything already stored, copy each object over itself with SSE, using your
   provider's tools (on AWS: S3 Batch Operations "Copy"). Axiom does not rewrite existing
   objects.

Rollback: unset the new variables, except `AXIOM_S3_SSE`, which server mode requires (use
`none` to stop requesting encryption). Objects written meanwhile stay encrypted and readable.
No metadata or migration changes are involved.

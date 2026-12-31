# ADR-024: Object storage hardening: private buckets, encryption, versioning, deletion

- Status: accepted (2026-12-31)
- Builds on [ADR-014](ADR-014-server-storage-postgres-s3-backups.md) (S3-compatible artifact
  storage) and [ADR-015](ADR-015-worker-pools-job-sandbox.md) (project scope in jobs).
  Guide: [deployment/object-storage.md](../deployment/object-storage.md). Examples:
  [deploy/s3/](../../deploy/s3/).

## Context

A review of the S3 integration against the hardening request found these were already in place:

- content-addressed keys that never contain user input;
- verified https, and a SHA-256 checksum on every upload, checked by the server;
- a hash check of every download before it enters the cache;
- upload before metadata, so a failed upload leaves no metadata;
- no presigned URLs: browsers download through the API with RBAC and audit;
- a per-project store in jobs;
- optional `AXIOM_S3_SSE` that had to be confirmed by the server.

The gaps:

1. **Nothing checked the bucket.** A public bucket (public ACL, public policy, or anonymous
   listing) would have been used without a word.
2. **Encryption was optional and partial.**
   - Server mode started without `AXIOM_S3_SSE`.
   - With it set, an object stored *before* encryption was configured was reused as it was
     (`has()` only compared size and hash).
   - A KMS upload was accepted under any key.
3. **Plain http** was accepted to any loopback endpoint without being asked for.
4. **Versioning** was neither required nor reported.
5. **No deletion path.** Unreferenced content was only reported (Build.md §4 requires
   reference checks and owner approval). Any future deletion would race with de-duplication:
   an import that finds identical content already stored reuses it, and the reuse could
   happen just as the content is deleted.
6. **Logs.** The AWS SDK logs signed URLs and headers at DEBUG. A root logger set to DEBUG
   would have written them.
7. **Single PUT.** Content over 5 GiB would fail in a provider-specific way.

The SeaweedFS 4.59 test service was probed for what an S3-compatible provider really does:

- SSE-S3 works with a key-encryption key (`WEED_S3_SSE_KEK`) and is refused without one.
- Versioning and delete markers work.
- ACL reads work; ownership controls report `BucketOwnerEnforced`.
- Anonymous requests are refused.
- A wrong checksum is refused (`BadDigest`).
- There is no public access block, policy-status or default-encryption API.

AWS documents all of these APIs. MinIO's SSE-S3 needs a configured KMS. So *providers differ*,
and the checks must say "cannot tell" rather than assume.

## Decision

1. **Bucket checks at start-up** (`S3BlobRemote.verify_bucket`, API and runner). Read-only
   requests:
   - anonymous (unsigned) list and read of an existing object;
   - ACL grants to AllUsers/AuthenticatedUsers;
   - policy status;
   - public access block;
   - ownership controls;
   - versioning;
   - default encryption;
   - Object Lock.

   Each result is `ok`, `unsafe`, `unverified` (the provider cannot report it, or the
   credentials may not read it) or `info`. `AXIOM_S3_CHECKS=auto` (default) refuses to
   start on `unsafe` (`object_store_unsafe`) and warns on `unverified`; `strict` refuses
   both. `axiom-admin storage-check` prints the same checks. With `--other-bucket` it also
   confirms the credentials are refused elsewhere.
2. **Encryption at rest.**
   - `AXIOM_S3_SSE` is required in server mode: `AES256`, `aws:kms`, or an explicit `none`
     (for providers that encrypt by other means).
   - Every PUT requests it, and the response must confirm it. With an ARN in
     `AXIOM_S3_KMS_KEY_ID`, the response must also name that key.
   - `has()` returns false for stored content that is not encrypted as configured, so it is
     uploaded again.
   - `AXIOM_S3_KMS_KEY_ID` without `aws:kms` is refused.
3. **TLS.** http only to a loopback endpoint with `AXIOM_S3_ALLOW_LOOPBACK_HTTP=1` (tests).
   It is shown as `unverified` in server mode.
4. **Versioning.** `AXIOM_S3_VERSIONING=required` refuses to start unless it is `Enabled`.
   The test services and CI run that way.
5. **Deletion** (`services/storage_gc.py`, `axiom-admin storage-delete-orphans`):
   - It is a dry run unless `--confirm` is given. A confirmed run is audited.
   - Only objects older than `AXIOM_S3_ORPHAN_GRACE_DAYS` (default 30, never shortened by a
     flag) and unreferenced by any artifact are candidates.
   - The reference and the object's age are checked again just before each delete.
   - Closing the de-duplication race: `has()` uploads reused content again when it is older
     than half the grace period. Live content therefore always has a recent timestamp.
     Content reused by an import is never older than grace/2, so it is never a candidate.
   - After a delete, on a versioned bucket, the delete marker is removed again (restoring
     the object) if the content became referenced, or if a newer version appeared (an upload
     that landed in between).
   - On an unversioned bucket that cannot be undone, and such content is reported `lost`.
   - API and runner credentials need no delete right. The examples give it only to a
     maintenance identity.
6. **Logs and errors.** `quiet_sdk_loggers()` pins the botocore, boto3, s3transfer and
   urllib3 loggers at WARNING. Errors keep carrying an operation and the provider's error
   code only.
7. **No presigned URLs**, now enforced by a test that searches the code. Objects are reached
   only by Axiom's processes. Browsers go through the API, which checks project membership on
   every request.
8. **Single PUT, at most 5 GiB.** Larger content is refused up front (`object_too_large`).
   One request means an object appears whole or not at all, so there are no multipart
   leftovers.
9. **Examples** for AWS:
   - a bucket policy denying non-TLS, TLS < 1.2, uploads without SSE-KMS or with another key,
     ACL changes, and object access by any principal not on the list;
   - IAM for the app (no delete) and for maintenance;
   - lifecycle (abort multipart, noncurrent expiry);
   - public access block and default encryption.

   MinIO policies and commands, and SeaweedFS notes. A test checks that the examples parse
   and hold placeholders only.

## Not done: per-project and per-pool isolation in the bucket

Keys are global content addresses, and identical content is stored once across projects.
The bucket therefore cannot tell projects apart. Credentials that read one project's object
can read all of them. Project isolation stays in Axiom: the API's membership check, and the
job's `ProjectScopedStore`. All worker pools share the bucket credentials.

Per-project key namespaces (`<prefix>projects/<id>/blobs/...`) would allow prefix-scoped IAM
per project or pool, at the cost of cross-project de-duplication and a migration of every
existing object and locator. That is a storage-layout change that needs the owner's
decision. It is recorded as an open item, not attempted.

## Consequences

- **Breaking:**
  - server mode with `AXIOM_S3_BUCKET` refuses to start without `AXIOM_S3_SSE`;
  - an http loopback endpoint needs `AXIOM_S3_ALLOW_LOOPBACK_HTTP=1`;
  - a bucket that allows anonymous listing or reading, has public ACL grants or a public
    policy refuses start-up.
- Start-up makes about ten more read requests to the store (two of them anonymous).
- Content reused after half the grace period is uploaded again: some extra PUTs in exchange
  for safe deletion.
- Objects stored before encryption are re-encrypted only when reused. Re-encrypting
  everything is a provider-side copy (documented).
- No schema migration and no new dependency.

## References

- AWS S3: blocking public access, Object Ownership, bucket policies (`aws:SecureTransport`,
  `s3:TlsVersion`, `s3:x-amz-server-side-encryption`), SSE-S3 and SSE-KMS, versioning,
  lifecycle configuration, checksums (`x-amz-checksum-sha256`), Object Lock:
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/
- SeaweedFS server-side encryption (`WEED_S3_SSE_KEK`):
  https://github.com/seaweedfs/seaweedfs/wiki/Server-Side-Encryption
- MinIO SSE-S3 (requires a KMS):
  https://min.io/docs/minio/linux/administration/server-side-encryption/server-side-encryption-sse-s3.html

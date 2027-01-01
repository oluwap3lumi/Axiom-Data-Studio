# External audit trail examples (ADR-029)

Guide: [docs/operations/audit.md](../../docs/operations/audit.md).

`axiom-admin audit-checkpoint` copies each signed checkpoint and the events it covers to a
bucket of its own, with S3 Object Lock, so a replaced or truncated database can be detected
from outside it. Nothing in the bucket is ever overwritten or deleted by Axiom.

| File | What it is |
| --- | --- |
| `aws/iam-audit-writer.json` | Credentials for the checkpoint host: add new objects, read them back, never delete or weaken the bucket. |
| `aws/iam-audit-reader.json` | Credentials for `audit-verify` and `audit-export` (and auditors): read only. |
| `aws/object-lock.json` | Default retention for the bucket (COMPLIANCE, 400 days). Match `AXIOM_AUDIT_S3_LOCK_DAYS`. |
| `aws/bucket-policy.json` | TLS only, uploads must carry an Object Lock mode, deletes only by a break-glass role. |
| `aws/lifecycle.json` | Expire objects after about seven years, once their lock has ended. Set it to your own record-keeping rule, or remove it to keep the trail forever. |
| `../monitoring/systemd/axiom-audit-checkpoint.{service,timer}` | Linux: hourly checkpoint and external copy. |
| `../monitoring/systemd/axiom-audit-verify.{service,timer}` | Linux: daily verification against the bucket. |

Replace `AXIOM_AUDIT_BUCKET`, `AXIOM_AUDIT_PREFIX` (for example `prod/`), `ACCOUNT_ID` and
`AXIOM_AUDIT_BREAK_GLASS` before use.

- Object Lock must be enabled when the bucket is created, and versioning stays on.
- Use a bucket, and preferably an account, that the people who administer the database and
  the application hosts cannot administer. COMPLIANCE mode stops even the account root user
  from deleting a locked version before its date; GOVERNANCE mode does not stop a principal
  with `s3:BypassGovernanceRetention`.
- The application bucket (`AXIOM_S3_BUCKET`) and the backup bucket are refused as the audit
  destination.

These policies follow the AWS S3 Object Lock documentation. In testing they were exercised
only against SeaweedFS's S3 Object Lock API, not against a real AWS account.

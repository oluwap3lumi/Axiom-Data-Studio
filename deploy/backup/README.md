# Backup and disaster-recovery examples (ADR-028)

Guide: [docs/operations/backup-and-recovery.md](../../docs/operations/backup-and-recovery.md).

| File | What it is |
| --- | --- |
| `restore-drill.sh` | Restores the newest off-site backup into a scratch environment, verifies it and times it. Run on a recovery-test machine. |
| `axiom-backup-task.ps1` | Registers a nightly Windows scheduled task (local mode): backup, then prune. |
| `../monitoring/systemd/axiom-backup.{service,timer}` | Linux: nightly backup, off-site copy, then prune. |
| `aws/iam-backup-writer.json` | Credentials for backup hosts: write new copies, never delete or weaken the bucket. |
| `aws/iam-restore-reader.json` | Credentials for the restore drill and for recovery: read only. |
| `aws/object-lock.json` | Default retention for the off-site bucket (COMPLIANCE, 35 days). |
| `aws/bucket-policy.json` | TLS only, uploads must carry an Object Lock mode, deletes only by a break-glass role. |
| `aws/lifecycle.json` | Expire copies after about 13 months, once their lock has ended. |

Replace `AXIOM_BACKUP_BUCKET`, `AXIOM_BACKUP_PREFIX` (for example `prod/`), `ACCOUNT_ID` and
`AXIOM_BACKUP_BREAK_GLASS` before use. Object Lock must be enabled when the bucket is created,
in a different region (or account, or provider) from the application's bucket. These policies
follow the AWS documentation; they were not applied to a real AWS account in testing.

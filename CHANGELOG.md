# Changelog

## Unreleased (P8, in development)

- **Server mode, first part (not yet for internet deployment):** sign-in through an OpenID Connect provider, project roles (viewer, editor, owner), private copilot conversations, and an audit log with a hash chain (`axiom-admin audit-verify`). Local mode is unchanged. See ADR-013 and `docs/security/multi-user-threat-model.md`.
- **Shared storage for server deployments:** metadata in PostgreSQL (`AXIOM_DATABASE_URL`, TLS required off this computer) and artifact content in S3-compatible object storage (`AXIOM_S3_*`, checked on every download, optional server-side encryption). Backups work the same on both setups, and a local workspace moves onto server storage by backing up and restoring. Database migration `0013` adds an explicit job queue order. See ADR-014.
- **Job isolation between projects:**
  - Job code sees only its own project's records and artifact files.
  - On Linux, job processes run in a Landlock sandbox (files, programs, network ports). On Windows, jobs can't start other processes.
  - Settings: `AXIOM_JOB_SANDBOX` (`auto`, `required` or `off`).
  - Worker pools: runners started with `AXIOM_WORKER_POOL` take only their pool's jobs; `axiom-admin pools` lists them and `axiom-admin set-pool` moves a project.
  - Database migration `0014`. See ADR-015.
- **Read-only database and API connections** (Connections page):
  - Load PostgreSQL and SQL Server tables or JSON REST APIs into datasets. Each load makes a new version; a load with no changes makes none.
  - Full or incremental loads (by a watermark column, merged by key). Incremental loads do not see deleted rows.
  - Column changes are reported; removed or retyped columns fail the load.
  - Passwords and tokens are stored encrypted (`AXIOM_SECRETS_KEY` or a key file) and never shown again. Only project owners add secrets and connections.
  - Outbound address checks: server mode refuses private, loopback and cloud-metadata addresses unless `AXIOM_CONNECTOR_ALLOWED_HOSTS` lists them; Axiom's own services are always refused. REST redirects are never followed.
  - Health checks per connection. New dependencies: python-tds (MIT), pyOpenSSL (Apache-2.0).
  - Database migration `0015`. See ADR-016.

## 0.1.0 (unreleased)

First packaged version, for a single user on one computer.

- **Data:** import CSV, XLSX and Parquet into immutable snapshots; profiles, quality checks and exports.
- **Workflows and SQL:** visual pipelines with saved revisions, lineage and caching; a read-only SQL workspace.
- **Statistics:** descriptive, diagnostic and inferential methods with assumptions, effect sizes and intervals.
- **Models:** regression, classification, clustering and forecasting with held-out evaluation.
- **Causal, mechanistic and qualitative analysis.**
- **Decision Lab:** linear and integer optimisation, scenarios, uncertainty and decision briefs.
- **Export:** runnable Python, notebook and SQL from a workflow; import into another workspace.
- **Reports and schedules:** reports that trace every number to its source; schedules that run while Axiom is running.
- **AI copilot:** optional and off by default.
- **Command line, backup and restore.**

Known limits are listed in the documents under `docs/methods/`.

# Changelog

## Unreleased (P8, in development)

- **Server mode, first part (not yet for internet deployment):** sign-in through an OpenID Connect provider, project roles (viewer, editor, owner), private copilot conversations, and an audit log with a hash chain (`axiom-admin audit-verify`). Local mode is unchanged. See ADR-013 and `docs/security/multi-user-threat-model.md`.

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

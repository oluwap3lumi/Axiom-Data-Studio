# ADR-017: Observability, signed outputs and load testing

- Status: accepted (P8.5, 2026-12-27)

## Context

Build.md P8 ends with: "Multi-user scale benchmarks, observability, signed artifacts/plugins, plugin SDK and deployment review. Do not claim enterprise readiness without threat model, security testing, backup restore and load evidence."

The project owner chose (2026-12-27):

- Observability: built in, no new dependencies.
  - JSON logs with request, job and run ids.
  - A Prometheus-format `/metrics` endpoint behind its own token.
  - Readiness checks.
- Signing: Ed25519 with one key per deployment, using the `cryptography` library that is already a dependency.
  - Signed: report renders, workflow exports and backup manifests.
  - Checked by `axiom-admin verify` and by the API.
  - Release packages are not signed.
- Load testing: a scripted run on this computer.
  - Simulated signed-in users on PostgreSQL + S3, at 10, 25 and 50 users.
  - A short smoke run in the Linux CI services job.
- Left out: the plugin SDK (an earlier P8 decision). Nothing that installs or runs third-party code was added.

Constraints from AGENTS.md:

- Never log raw sensitive rows, tokens or connection strings.
- No new services, paid infrastructure or copyleft dependencies.
- Do not claim enterprise readiness.

## Decisions

### 1. Logs (`axiom_api.observability`)

- **Format.** `AXIOM_LOG_FORMAT=json|text|auto` and `AXIOM_LOG_LEVEL`. `auto` gives JSON in server mode and text in local mode.
- **Fields.** One JSON object per line: `ts` (UTC), `level`, `service` (`api`, `runner` or `job`), `logger`, `message`, plus `request_id`, `job_id` and `run_id` from context variables when set.
- **Request lines.** The API writes one `request` line per request with the method, the route *template* (never the filled-in path), the status and the duration.
- **Exceptions.** An exception is logged as its type and up to 20 stack frames (file, line, function). The exception message is never logged, because messages can carry data values (a parser error quoting a cell, a driver error quoting a row). The API's error responses already work this way.
- **Unchanged.** Log messages are fixed text with ids. No row values, SQL text, tokens or secrets are added. uvicorn's access log is turned off; the request line replaces it, without query strings.

### 2. Metrics

- **Endpoint.** `GET /api/v1/metrics` serves Prometheus text format 0.0.4.
  - It is only served with `Authorization: Bearer <AXIOM_METRICS_TOKEN>`. The token must be at least 32 characters.
  - Without a configured token, or with a wrong one, the answer is 404, as if the endpoint did not exist. The service token is not accepted.
  - The endpoint is not in the OpenAPI schema.
- **Rendering.** The exposition code is about 100 lines and in process. The official `prometheus_client` (Apache-2.0) was considered. It was not needed for counters and histograms in one process and would be a new dependency.
- **Series.**
  - `axiom_info{version, schema_revision, mode, metadata, object_store}`.
  - `axiom_http_requests_total{method, route, status}` and the histogram `axiom_http_request_duration_seconds{method, route}`. Labels use route templates, so the number of series is bounded.
  - `axiom_audit_write_failures_total`.
  - From the jobs table at scrape time:
    - `axiom_jobs{state, kind, pool}`;
    - `axiom_job_queue_oldest_age_seconds{pool}`;
    - `axiom_jobs_lease_expired{pool}`, for running jobs whose runner stopped renewing;
    - `axiom_job_start_delay_seconds{pool, quantile}`, the queue delay of jobs started in the last 15 minutes.
- **Scope.** HTTP counters are per API process, so scrape every API host. Job series come from the shared database and are the same on every host.

### 3. Readiness

- **Endpoint.** `GET /api/v1/ready` answers 200 or 503 with `{status, version, checks}`. The checks are:
  - the metadata database answers;
  - its schema is at this version's migration head;
  - the object store answers (when configured);
  - the signing key loads.
- **Content.** Only check names and booleans, never error text. `GET /api/v1/health` is unchanged; it is the liveness check.

### 4. Signed outputs (`axiom_api.signing`)

- **Envelope.** `{"format": "axiom-signature/1", "statement", "signature", "public_key", "key_id"}`.
  - The Ed25519 signature covers `b"axiom-signature/1\n"` followed by the canonical JSON of the statement: sorted keys, no spaces, UTF-8.
  - The statement includes `key_id` (the first 16 hex digits of the SHA-256 of the raw public key) and `signed_at`.
  - Anyone with the public key can verify, without Axiom.
- **Key.** One key per deployment:
  - `AXIOM_SIGNING_KEY` holds a base64 32-byte seed; several API hosts must share it this way.
  - Otherwise the key is `<AXIOM_HOME>/secrets/artifact_signing_key`, created on first use with `O_EXCL` and mode 0600. A symbolic link there is refused.
  - `AXIOM_SIGNING_TRUSTED_KEYS` lists earlier public keys, so old signatures keep verifying after a rotation.
  - The key is separate from the model-bundle HMAC key from P5. That key protects pickles inside one workspace; this one is meant to be published.
- **What is signed.**
  - *Report renders.* The JSON, HTML and CSV artifacts. The statement holds the artifact id, kind, project, run, sha256, size and media type. Envelopes are stored in `artifact_signatures` (migration 0016).
    - Renders made by the API route are signed in the same transaction.
    - Scheduled renders run in the runner. The runner parent process signs them after the job succeeds and before it records the success.
    - Job processes never hold the key: their settings drop it, `axiom-runner` removes it from the environment, the sandbox does not grant the key file, and the signatures table is invisible to job sessions.
  - *Workflow export zips.* `axiom-signature.json` lists the sha256 of every other member, with the revision and project ids. The other members stay byte-for-byte reproducible; only this file changes between downloads, because of `signed_at`.
  - *Backups.* `manifest.sig.json` signs the sha256 of `manifest.json`, which already lists the sha256 of every file. The backup still excludes all keys, including the new signing key and the P8.4 connector key.
- **Verdicts.** A verdict has three parts: `signature_valid` (under the embedded key), `key_trusted` (that key is this deployment's or listed as trusted) and `content_matches` (the bytes hash to what was signed). `verified` requires all three.
  - API:
    - `GET /signing-key`;
    - `GET /artifacts/{id}/signature`, which returns the envelope to save beside the download;
    - `GET /artifacts/{id}/verification`, which re-reads the stored bytes;
    - `GET /report-renders/{id}/verify`, which now includes a check for each of the three files.
  - CLI:
    - `axiom-admin verify <backup|export.zip>`;
    - `axiom-admin verify <file> --signature <file.sig.json> [--public-key B64] [--require-signature]`;
    - `axiom-admin signing-key`.
  - *Backups specifically:*
    - an invalid signature makes verify and restore fail;
    - an unsigned (older) backup or an untrusted key is reported but does not block a restore, because a restore on a new machine may not hold the original key;
    - use `--require-signature` to insist.
- **What a signature means.** "This deployment's key signed these exact bytes." It does not make the content correct, and it is only as trustworthy as the private key is secret. It is not a timestamp authority; `signed_at` is the signer's own clock.

### 5. Load test (`scripts/load_test.py`)

- **Setup.** The script starts real processes on PostgreSQL + S3 (the Docker test services):
  - N API processes in server mode with JSON logs;
  - M runners with process isolation;
  - a small synthetic REST source.
- **Users.** Sessions are created in the database the way a completed sign-in stores them. Requests carry the service token and the session cookie, as the BFF sends them.
- **Workload.** Each simulated user owns a project and repeats a weighted mix, with think time:
  - list projects, datasets and jobs;
  - preview;
  - read the profile;
  - read-only SQL;
  - upload + import;
  - profile run;
  - connector load.
- **Output.** For each level: requests per second, p50/p95/p99 per operation, the error rate, and job queue delay, execution time and end-to-end time. Percentiles with no samples are null, not 0.
- **Not covered.** The BFF, the reverse proxy, a real identity provider, browsers and multi-host networks. The numbers describe one computer and are not capacity guarantees.
- **CI.** The services job runs 5 users for 30 s with `--max-error-rate 0`.
- **Bug found.** The first run exposed a real bug from P8.3. A job that queued a follow-up job (import → profile) computed the global queue number inside its project-scoped session, so it saw only its own project's jobs. Two projects could then get the same number, and the unique index rejected the second.
  - Fix: exactly that one aggregate statement (`axiom_api.jobs.NEXT_QUEUE_SEQ`) passes the scope filter. It reveals one integer.
  - Test: `test_jobs_queued_from_job_code_get_a_global_queue_number`.

## Consequences

- Operators get structured logs, a scrape target and a readiness probe without a new service. Dashboards and alerts are theirs to build; the deployment review lists suggested alerts.
- Signed outputs can be checked offline with the public key.
  - The private key must be backed up and protected like the secrets key. Losing it means new outputs get a new key; old signatures still verify if the old public key is listed as trusted.
  - Compromise means rotating the key and distrusting the old one.
- Load numbers are evidence for one machine and one workload mix. They are recorded in `docs/deployment/server-review.md` with the machine described. Linux numbers come from CI's smoke run only, which is short.

## Alternatives not chosen

- **OpenTelemetry SDK and exporters.** Many dependencies and a collector to run. It can be added later behind the same context variables.
- **Sigstore/cosign or minisign for outputs.** These need external services or a new binary. Ed25519 envelopes cover the stated need.
- **Signing release packages.** Out of scope by the owner's decision.
- **k6, Locust or JMeter.** New tools or dependencies. A Python script with `httpx` (already installed) drives the same API.

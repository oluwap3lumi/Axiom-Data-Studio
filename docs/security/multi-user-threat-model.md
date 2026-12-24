# Multi-user threat model (server mode, P8)

Status: **P8.3 slice.** This covers sign-in, project roles and the audit log (P8.1), shared storage with backups (P8.2), and worker pools with the job sandbox (P8.3). Server mode is not approved for internet deployment until the open items below are closed with evidence (Build.md P8: "Do not claim enterprise readiness without threat model, security testing, backup restore and load evidence"). Local mode is covered by `local-threat-model.md` and is unchanged.

## Deployment assumed

One organisation per deployment (ADR-013). A TLS reverse proxy run by the operator forwards `https://<public host>` to the web server on loopback. The API and runner listen on loopback only. The identity provider is the organisation's own OpenID Connect provider.

## Actors

| Actor | Trust |
|---|---|
| Signed-in member of a project | trusted within their role in that project |
| Signed-in user who is not a member | untrusted for that project |
| Anyone on the network without a session | untrusted |
| Administrator (verified address in `AXIOM_ADMIN_EMAILS`) | sees all users and the whole audit log; no automatic access to project data |
| Server operator (OS access to the host) | fully trusted: can read the database, files and secrets |
| Identity provider | trusted to authenticate people and verify addresses |

## Threats and controls (P8.1)

| Threat | Control | Test |
|---|---|---|
| Forged or replayed ID token | signature against provider JWKS; asymmetric algorithms only; issuer, audience, `azp`, expiry, nonce; discovery issuer must match | `test_sign_in_rejects_forged_or_misdirected_responses` (10 cases incl. `alg=none`, HS256 with public key, wrong key, wrong audience, issuer, nonce, expiry) |
| Code interception | PKCE S256; confidential client secret held by the API only (launcher keeps it from the web process) | fake provider rejects a wrong verifier; `test_real_provider_refusals` (code replay) |
| Login CSRF / sign-in fixation | state bound to a per-browser cookie, single use, 10 minutes; new session token on every sign-in | `other_browser`, `no_login_cookie` cases; state reuse in `test_sign_in_uses_pkce_...` |
| Open redirect after sign-in | `return_to` must be a same-site path; the BFF passes on only same-site paths or the issuer's address | `test_return_to_stays_on_this_site`, `policy.test.ts` "server mode" |
| Session theft from the database | only SHA-256 of tokens stored | `test_sign_in_uses_pkce_...` |
| Session theft via script | HttpOnly cookie; strict CSP; `__Host-` prefix and Secure over https | header and cookie assertions |
| Stale sessions | 60-minute idle and 12-hour maximum; sign-out revokes; disabled users lose sessions at once | `test_sessions_expire_idle_out_revoke_...` |
| Unverified address used to gain access or admin | domain rule and admin list require `email_verified`; members added only by verified address | `test_allowed_domains_and_unverified_addresses`, `test_admins_and_project_creation_policy` |
| Reading another project by id (IDOR) | every path id resolved to its project; membership required; 404 for non-members | `test_every_route_refuses_people_outside_the_project` (every OpenAPI route with a path id, with real ids from another project) |
| Mixing ids from two projects in one request | path ids must share one project; body ids checked by services | `test_resources_from_two_projects_cannot_be_mixed` |
| New route added without a rule | unclassified routes return 500; schema-wide test | `test_every_route_has_an_access_rule`, `test_decide_refuses_unclassified_routes` |
| Probing project names or ids | 404 identical to a missing id; names unique per creator | sweep test; `test_roles_viewer_editor_owner_and_the_last_owner` |
| Privilege escalation inside a project | role checks per method; owners only for members and audit; last owner protected | `test_roles_...` |
| Reading someone else's copilot conversation | conversations private to their creator | `test_copilot_conversations_are_private` |
| Cross-site requests with the user's cookie | SameSite=Lax; BFF requires same-origin Origin (scheme included), Fetch Metadata and `X-Axiom-CSRF` for POST; the only cross-site GET allowed is the sign-in callback | `policy.test.ts` |
| DNS rebinding / wrong host | BFF accepts only the public host; API accepts only loopback | `policy.test.ts`, `test_untrusted_host_rejected` |
| Denying actions after the fact | hash-chained audit of sign-ins, refusals, changes, downloads and audit reads; `axiom-admin audit-verify` | `test_audit_log_records_changes_denials_and_downloads_without_secrets` (incl. editing and deleting an event) |
| Secrets or data in the audit log | ids and route names only; no bodies, values, cookies or tokens | same test checks tokens and data values are absent |

## Threats and controls (P8.2, shared storage)

| Threat | Control | Test |
| --- | --- | --- |
| Tampered or corrupted object in the bucket served as data | content-addressed keys; downloads hashed and compared with the address before entering the cache; upload checked by the server (`ChecksumSHA256`) and by size + recorded sha256 | `test_object_tampered_in_the_bucket_is_refused`, `test_tampered_or_mismatched_objects_are_refused` |
| Metadata or credentials read on the network | PostgreSQL to any non-local host only over verified TLS (≥1.2); S3 endpoint https unless local; URL options that weaken TLS refused | `test_remote_postgres_requires_verified_tls`, `test_unsafe_or_incomplete_storage_settings_are_refused` |
| Artifact content readable on the storage provider's disks | `AXIOM_S3_SSE` requests server-side encryption on every upload; an unconfirmed upload fails | `test_requested_encryption_must_be_confirmed` (stub client; not tried against a real encrypting provider) |
| Storage credentials leaking into errors or logs | errors carry a code and the provider's error name only; secrets kept out of `repr` | `test_object_store_errors_are_safe`, `test_wrong_object_store_credentials_stop_start_up` |
| Lost updates or duplicate names when several hosts write | one advisory lock per write transaction (same guarantees as SQLite) | `test_two_instances_share_one_database_and_bucket`, the whole suite on PostgreSQL (CI `server-storage`) |
| Restore overwriting a live deployment | restore only into an empty directory and an empty database; archive verified first; blobs before metadata | `test_local_workspace_moves_to_server_storage_and_back`, `test_backup_restore.py` on both storage setups |

## Threats and controls (P8.3, worker pools and job sandbox)

| Threat | Control | Test |
| --- | --- | --- |
| A bug in job code reads or changes another project's rows | job sessions add a project criterion to every entity; writes checked before flush; raw SQL and bulk inserts refused; user, member, audit and copilot tables invisible; every table must have a rule | `test_scoped_sessions_hide_and_protect_other_projects`, `test_every_table_has_a_scope_rule`, the whole suite (every handler runs with the scope) |
| A bug in job code opens another project's artifact content | the job store opens only locators referenced by the project's artifacts or stored by the job | `test_scoped_store_opens_only_the_projects_content`; probe in real job processes |
| A crafted file exploits a parser and the job reads secrets or other data on the host | Linux: Landlock allows only the runtime, the job's staging, the blob cache, the signing key (and SQLite files in local mode); directories containing the data home are never granted | `test_job_process_is_sandboxed_and_scoped` (service token, home listing, a file beside the home and writes into the home all refused) |
| A compromised job starts programs (shells, downloaders) | Linux: no execute right anywhere; Windows: Job Object allows one process | same test, `start_program` on both platforms |
| A compromised job opens network connections or listens | Linux (Landlock ABI ≥ 4): outgoing TCP only to the database and object store ports; no listening | same test, refused connection to another local port; allowed connection to PostgreSQL in the CI `server-storage` job |
| A compromised job signals or kills the runner | Linux (ABI ≥ 6): signals scoped to the sandbox | recorded in `resource_usage.sandbox.signals` |
| Secrets the job never needs are read from its environment or settings | job settings drop the OIDC client secret and service token; `axiom-runner` removes those and `ANTHROPIC_API_KEY` from its environment; jobs no longer load the service token file | code review; `test_job_process_is_sandboxed_and_scoped` |
| Jobs of one group of projects affect another group | worker pools: a runner claims only its pool's jobs; operators move projects with an audited command | `test_runners_take_only_their_pools_jobs`, `test_moving_a_project_moves_its_queued_jobs`, `test_admin_pool_commands_are_audited` |
| A sandbox silently not applied | each run records the mechanism; `AXIOM_JOB_SANDBOX=required` refuses to start without Landlock and fails jobs whose sandbox fails; CI requires it on Linux | `test_required_sandbox_refuses_to_start_where_unavailable`, `AXIOM_TEST_REQUIRE_SANDBOX=1` in CI |

## Open items (must be closed before an internet deployment)

1. **Backup archives are not encrypted by Axiom** and contain all project data; keep them on encrypted media with restricted access. Database storage encryption is the database operator's job. Server-side encryption has been checked against a stub only.
2. **Worker isolation limits (P8.3):**
   - All pools share one database role and one bucket. A compromised job can read every project's metadata and artifact content with those credentials; the project scope runs inside the job and does not stop that. Per-pool database roles with row-level security and per-pool bucket credentials are not implemented.
   - Pools are only as separate as the operator makes them: separate OS users (or hosts) and separate `AXIOM_HOME` per pool.
   - Windows runners have no file or network sandbox, only the one-process limit. Internet deployments should run runners on Linux with `AXIOM_JOB_SANDBOX=required`.
   - Landlock does not cover UDP (DNS) or `fork()`; set a cgroup `pids` limit for the runner service.
3. **Rate limiting** of sign-in and API requests, and account lock-out, are not implemented; rely on the identity provider and reverse proxy for now.
4. **Audit integrity against the operator:** the hash chain detects edits but an operator can rewrite the whole chain. Forwarding events to an external append-only store is not implemented.
5. **Audit completeness:** events for allowed changes are written after the change commits; a crash in between loses the event (failures are logged).
6. **Single sign-out** at the provider and back-channel logout are not implemented.
7. **HSTS and TLS settings** are the reverse proxy's job and are not checked by Axiom; the deployment review (P8.5) will document them.
8. **Load and abuse testing** (many users, large audit logs) has not been done (P8.5).

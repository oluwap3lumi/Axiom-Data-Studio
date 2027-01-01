# Multi-user threat model (server mode, P8)

Status: **P8.4 slice.** This covers sign-in, project roles and the audit log (P8.1), shared storage with backups (P8.2), worker pools with the job sandbox (P8.3), and read-only connectors with stored secrets (P8.4). Server mode is not approved for internet deployment until the open items below are closed with evidence (Build.md P8: "Do not claim enterprise readiness without threat model, security testing, backup restore and load evidence"). Local mode is covered by `local-threat-model.md` and is unchanged.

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
| Metadata or credentials read on the network | PostgreSQL only over verified TLS (≥1.2) to every host, loopback included unless explicitly allowed for tests (ADR-023); S3 endpoint https unless local; URL options that weaken TLS refused | `test_remote_postgres_requires_verified_tls`, `test_tls_is_used_everywhere_except_allowed_loopback`, `test_unsafe_or_incomplete_storage_settings_are_refused` |
| Artifact content readable on the storage provider's disks | `AXIOM_S3_SSE` requests server-side encryption on every upload; an unconfirmed upload fails (required in server mode since ADR-024) | `test_requested_encryption_must_be_confirmed`, `test_objects_are_encrypted_at_rest_and_checked_on_upload` (SeaweedFS SSE-S3) |
| Storage credentials leaking into errors or logs | errors carry a code and the provider's error name only; secrets kept out of `repr` | `test_object_store_errors_are_safe`, `test_wrong_object_store_credentials_stop_start_up` |
| Lost updates or duplicate names when several hosts write | one advisory lock per write transaction (same guarantees as SQLite) | `test_two_instances_share_one_database_and_bucket`, the whole suite on PostgreSQL (CI `server-storage`) |
| Restore overwriting a live deployment | restore only into an empty directory and an empty database; archive verified first; blobs before metadata | `test_local_workspace_moves_to_server_storage_and_back`, `test_backup_restore.py` on both storage setups |

## Threats and controls (ADR-023, the PostgreSQL metadata database)

| Threat | Control | Test |
| --- | --- | --- |
| Metadata, passwords or session hashes read or changed on the network | verify-full TLS 1.2+ for every connection; a server that declines TLS gets no start-up message (the driver's unverified "prefer" mode is never used); the guide's `pg_hba` has `hostssl` lines only | `test_untrusted_or_mismatched_certificates_are_refused`, `test_a_server_without_tls_is_refused_not_used_in_plaintext`, `test_the_server_refuses_plaintext_too`, `test_connections_are_tls_with_a_verified_certificate` |
| An application bug or injected statement changes the schema, roles, server files or settings | separate owner, app and worker roles from `provision.sql`; the app and worker roles own nothing and may create nothing; the API and runner refuse superusers, administrative attributes and roles, and (external migrations) any ownership or CREATE right | `test_the_app_role_cannot_administer_the_database` (21 statements), `test_startup_refuses_administrators_and_table_owners`, `test_role_problems` |
| The audit trail edited or deleted through the application's credentials | the app role may only insert and read `audit_events`; the worker role has no access | `test_audit_log_records_changes_denials_and_downloads_without_secrets` (permission denied on PostgreSQL), `test_every_table_has_privilege_rules_and_identity_tables_stay_with_the_api` |
| A compromised job reads identities, sessions or memberships | the worker role has no privileges on users, sessions, sign-in attempts, administrator grants, members, audit or copilot tables | `test_the_worker_role_sees_only_what_jobs_need`, `test_api_as_app_role_and_runner_as_worker_role` |
| A new table reachable by roles that should not see it | grants derived from a classification that must cover every table; revoked and re-granted by every `axiom-migrate` | `test_every_table_has_privilege_rules_and_identity_tables_stay_with_the_api` |
| Version skew corrupting data (new code on an old schema) | with external migrations the API and runner refuse a schema that is not at their revision, and never run DDL | `test_api_refuses_a_schema_that_is_not_current`, `test_single_role_deployment_moves_to_separated_roles_keeping_its_data` |
| Concurrent or failed migrations leaving a broken schema | session advisory lock around upgrades; one transaction per revision; `--check` | `test_concurrent_migrations_wait_for_each_other`, `migrate --check` in the migration tests |
| Database errors leaking hosts, roles or statement parameters | `hide_parameters`; outages answer 503 `database_unavailable` with a fixed message; logs carry type and SQLSTATE only | `test_database_outage_answers_503_without_secrets`, `test_database_unavailable_classification` |
| Connection exhaustion taking the service down | bounded pools per process, pool timeout → 503, statement timeout, `pool_pre_ping` and recycling | `test_engine_options_follow_the_settings`, the load smoke test (2 APIs as app, 2 runners as worker) |

## Threats and controls (ADR-025, secrets and keys)

| Threat | Control | Test |
| --- | --- | --- |
| A copy of the workspace or a backup carries the keys that decrypt it | server mode refuses keys generated inside `AXIOM_HOME`; backups exclude keys; key escrow is a separate file for a separate offline recipient (must differ from the backup recipient) | `test_server_mode_needs_operator_supplied_keys`, `test_server_mode_never_generates_keys_in_the_workspace`, `test_key_escrow_is_separate_from_backups_and_recovers_the_keys` |
| Secrets committed, or test values deployed | repository scan of tracked files (and a one-off scan of all history); server mode refuses test-marked and placeholder secrets | `test_no_secrets_are_committed`, `test_server_mode_refuses_test_and_placeholder_secrets` |
| Secrets in logs, tracebacks or errors | `repr=False`; errors name variables not values; configured secret values masked in every log line and traceback | `test_configured_secrets_are_masked_in_log_lines_and_tracebacks`, `test_bad_secret_files_stop_start_up_without_showing_values`, `test_rotating_the_connector_key_keeps_every_secret_readable` (check output) |
| Key files readable or replaceable by other users | created 0600 with `O_EXCL`; others' access or a symbolic link refused on read (POSIX); secret files writable by others refused | `test_workspace_keys_others_can_read_are_refused`, `test_symbolic_link_key_files_are_refused`, `test_a_secret_file_others_can_change_is_refused`, `test_backup_identity_files_must_be_owner_only` |
| Key rotation makes stored data unreadable | keyring by stored key id; `secrets-rekey` in one transaction, skipping and reporting unknown keys; `secrets-check` counts items per key | `test_rotation_keeps_old_secrets_readable`, `test_rotating_the_connector_key_keeps_every_secret_readable` |
| A compromised signing key keeps vouching for forged outputs | `AXIOM_SIGNING_REVOKED_KEYS` overrides trust (also explicit keys); revoked current key refused; `signatures-resign` re-hashes content before re-signing | `test_signatures_are_domain_separated_and_revocation_beats_trust`, `test_revoking_a_signing_key_and_re_signing` |
| Nonce reuse or ciphertext transplant (AES-GCM) | random 96-bit nonce per encryption; associated data binds secret and project; per-file keys and counter nonces for backups | `test_nonces_are_unique_and_associated_data_binds_each_ciphertext`, `test_each_encrypted_backup_has_its_own_key_salt_and_nonces` |
| Malformed or missing production keys found only at first use | keys validated at start-up in every mode; server mode requires them | `test_malformed_keys_stop_start_up`, `test_a_revoked_current_signing_key_stops_start_up` |

## Threats and controls (ADR-024, object storage)

| Threat | Control | Test |
| --- | --- | --- |
| A public or misconfigured bucket exposes every project's content | start-up checks: anonymous list and read refused, no public ACL grants or public policy (refuse to start); public access block, ownership and anything the provider cannot report shown as `unverified` (refused with `AXIOM_S3_CHECKS=strict`); Axiom never sends ACLs | `test_public_exposure_refuses_start_up_even_in_auto_mode`, `test_what_a_provider_cannot_report_is_unverified_not_safe`, `test_bucket_checks_on_a_real_provider` |
| Content stored unencrypted, or under the wrong KMS key | `AXIOM_S3_SSE` required in server mode; every upload's encryption (and key ARN) confirmed; stored content not encrypted as configured is uploaded again when reused | `test_unencrypted_existing_content_is_uploaded_again`, `test_kms_uploads_must_use_the_configured_key`, `test_objects_are_encrypted_at_rest_and_checked_on_upload` |
| Credentials or content read on the network | https with verification; http only to loopback with `AXIOM_S3_ALLOW_LOOPBACK_HTTP=1`; example bucket policy denies non-TLS and TLS < 1.2 | `test_unsafe_or_incomplete_storage_settings_are_refused`, `test_plain_http_is_unsafe_except_on_loopback`, `test_s3_examples.py` |
| Storage credentials reach other buckets | example IAM names only Axiom's bucket and prefix; `storage-check --other-bucket` must answer `denied` | `test_scoped_credentials_cannot_reach_other_buckets` (SeaweedFS bucket-scoped identity), `test_other_buckets_must_refuse_the_credentials` |
| A user reads another project's objects | no presigned URLs; downloads only through the API with a membership check per request; jobs open only their project's artifacts | `test_stored_objects_are_reachable_only_through_project_membership`, `test_axiom_never_issues_presigned_urls`, `test_scoped_store_opens_only_the_projects_content` |
| Signed URLs or credentials leak through logs or errors | errors carry an operation and error code only; SDK loggers pinned at WARNING | `test_errors_and_logs_carry_only_the_error_code`, `test_sdk_request_logging_is_held_at_warning`, `test_object_store_errors_are_safe` |
| Deletion removes live content (an import reusing it at that moment) | dry run by default; audited `--confirm`; grace period that cannot be shortened; reference and age re-checked per object; reused content older than grace/2 is re-uploaded; on a versioned bucket a delete is undone if the content became referenced or was uploaded again | `test_only_old_unreferenced_content_is_deleted`, `test_content_referenced_or_refreshed_before_its_turn_is_skipped`, `test_versioned_delete_is_undone_if_the_content_became_referenced`, `test_deleting_orphans_keeps_referenced_content_and_can_be_undone` (SeaweedFS) |
| An interrupted or failed upload corrupts dataset metadata | one PUT per object (whole or absent), checksum checked by the server, metadata written only afterwards; over 5 GiB refused before sending | `test_failed_upload_leaves_nothing_in_the_cache`, `test_content_over_the_single_upload_limit_is_refused_before_sending`, `test_object_store_errors_are_safe` |
| Accidental or malicious deletion by the application | API and runner credentials need no delete right (example IAM); versioning (`AXIOM_S3_VERSIONING=required`) keeps deleted versions until lifecycle expiry; Object Lock optional | `test_required_versioning_must_be_enabled`, `test_required_versioning_refuses_an_unversioned_bucket`, `test_the_app_cannot_delete_or_change_acls` |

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

## Threats and controls (ADR-026, production job execution)

| Threat | Control | Test |
| --- | --- | --- |
| An exploited job forks (fork bomb) or starts processes some other way | seccomp: no `fork`/`vfork`/non-thread `clone`; `pids.max` per job; `TasksMax` per pool | `test_fork_bombs_cannot_start`; `test_thread_bombs_stop_at_the_task_limit` (Linux CI cgroup); `fork` probe |
| A thread created before the sandbox stays unrestricted (Landlock is per thread) | the sandbox is applied while the process has one thread, and refused otherwise; seccomp uses `TSYNC` | `test_sandbox_refuses_a_process_with_other_threads`; probe threads still work |
| An exploited job reads the runner's or another job's memory or environment | not dumpable, `/proc/self` only, seccomp refuses `ptrace`/`process_vm_*`/`pidfd_getfd`; `ProtectProc=invisible` | `parent_environ`, `parent_memory`, `ptrace_parent`, `dumpable` probes |
| An exploited job attacks the kernel (namespaces, mounts, `bpf`, `io_uring`, keyrings, modules) | seccomp denies them with `EPERM`; the unit's `RestrictNamespaces`, `SystemCallFilter`, `Protect*` | `new_namespace`, `mount` probes; `test_seccomp_filter_decisions` (both architectures) |
| An exploited job reaches the container engine, cloud metadata or other internal hosts | seccomp: IPv4/IPv6 sockets only; Landlock TCP ports; the unit's `IPAddressDeny=any` + allowlist; nftables example; the pool user in no `docker` group and `--check` refuses an accessible socket | `unix_socket`, `netlink_socket`, `metadata_endpoint` probes; `scripts/ci-runner-service.sh` (systemd `IPAddressDeny`, nftables rules for the pool user) |
| An exploited job reads host configuration in `/etc`, another pool's home, or a secret through a planted link or `..` | `/etc` allowlist; a pool's home is 0700 and owned by its user; Landlock checks the resolved target; jobs cannot create links | `etc_unlisted`, `other_pool_home`, `symlink_follow`, `symlink_create`, `traversal_open`, `traversal_store` probes |
| A job fills the disk, burns CPU or holds the slots of a pool | staging watchdog + `RLIMIT_FSIZE` (`disk_limit_exceeded`); `cpu.max`; `AXIOM_MAX_JOBS_PER_PROJECT` with a PostgreSQL advisory lock around claims | `test_staging_disk_limit_stops_the_job_and_cleans_up`, `test_a_single_file_beyond_the_disk_limit_is_refused`, `test_cpu_limit_throttles_a_busy_job`, `test_one_project_cannot_take_every_slot` |
| Production silently runs jobs unsandboxed or from an unsafe host | server mode requires process isolation, `required` sandbox and cgroup; host checks at start and in `ExecStartPre`; a job result without a Landlock + seccomp report is discarded | `test_server_mode_requires_sandboxed_limited_jobs`, `test_host_checks_flag_root_groups_and_sockets`, `test_pool_home_must_be_private_owned_and_dedicated`, `test_required_sandbox_reports_are_checked` |
| A killed runner leaves jobs running, staging or cgroups behind | `PR_SET_PDEATHSIG` / Job Object; staging owner records outside staging; the next runner removes dead runners' staging and sweeps job cgroups; staging removal restores permissions a job removed | `test_worker_termination_kills_the_job_and_the_next_runner_recovers`, `test_abandoned_staging_of_dead_runners_is_removed`, `test_force_rmtree_removes_trees_a_job_locked`, `test_sweep_removes_only_job_cgroups_left_behind` |

## Threats and controls (ADR-018, job memory)

| Threat | Control | Test |
| --- | --- | --- |
| A job (hostile input or a bug) exhausts the host's memory and starves other jobs or the API | Linux with a delegated cgroup: each job's process tree is limited by `memory.max` (no swap; an OOM kill stops the whole job) and recorded as `memory_limit_exceeded`; Windows: Job Object | `test_cgroup_limits_resident_memory_and_is_removed` (Linux CI with a delegated cgroup), `test_memory_budget_is_enforced` |
| Job code runs before its memory limit applies | the job process waits until `/proc/self/cgroup` shows its cgroup and otherwise refuses with `memory_limit_unavailable`; a failed placement kills it | `test_child_refuses_to_run_outside_its_cgroup` |
| A runner silently runs jobs with a weaker limit | `AXIOM_JOB_CGROUP=required` stops the runner at start-up with the reason; each run records `memory_enforcement` | `test_cgroup_required_fails_closed_without_one` |
| The runner is pointed at, or takes over, a cgroup it should not manage | `AXIOM_JOB_CGROUP_ROOT` must be absolute, under the cgroup2 mount, delegated and empty; a shared, root or v1 cgroup is refused; job cgroup names are generated from job ids only | `tests/unit/test_job_cgroups.py` |
| Jobs left running after timeout or cancellation keep using memory or CPU | `cgroup.kill` stops the job's whole process tree, then the cgroup is removed | same integration test |

## Threats and controls (ADR-019, rate limits)

| Threat | Control | Test |
| --- | --- | --- |
| One signed-in user (or a stolen session) floods the API or starts endless jobs, uploads and queries | token bucket per user for reads and for writes; `429 rate_limited` with `Retry-After` | `test_each_user_has_a_write_and_a_read_budget` |
| Sign-in is driven in a loop to exhaust the provider or the login state table | token bucket per client address on `/auth/login` and `/auth/callback` | `test_signin_is_limited_per_client_address` |
| Repeated forged or failed sign-in responses (guessing, replay) | after `AXIOM_SIGNIN_LOCKOUT_FAILURES` failures within the window, the address is refused for `AXIOM_SIGNIN_LOCKOUT_MINUTES`; cancelling at the provider does not count | `test_failed_signins_lock_the_address_out`, `test_cancelling_at_the_provider_is_not_a_failure` |
| A client forges its address to dodge limits or lock others out | the browser cannot send `X-Axiom-Client-IP` (dropped by the web server; the API accepts it only with the service token); the web server takes the address added by the outermost trusted proxy, never entries the client wrote; the shared key for unknown addresses is never locked out; IPv6 is limited per /64 | `policy.test.ts` (client address), `tests/unit/test_ratelimit.py` |
| Spoofed addresses exhaust the limiter's memory | at most 50,000 keys per table, least recently used dropped | `test_bucket_memory_is_bounded` |
| Logs collect client addresses | lock-outs are logged with a hashed address only | `test_redacted_keys_do_not_reveal_the_address` |

## Threats and controls (ADR-022, accounts, administrators and sign-out)

| Threat | Control | Test |
| --- | --- | --- |
| A second account (reassigned or self-set address) presents an administrator's verified e-mail | administrator = an active grant bound to the first account **and** a verified, listed address; refused grants are audited | `test_admin_rights_are_bound_to_the_first_verified_identity`, `test_an_address_shared_by_verified_accounts_needs_the_operator` |
| An unverified address claims administrator rights or a domain | unverified addresses never match `AXIOM_ADMIN_EMAILS` or `AXIOM_OIDC_ALLOWED_DOMAINS` | `test_unverified_or_unlisted_addresses_never_become_administrators`, `test_allowed_domains_and_unverified_addresses`, live `test_real_provider_refusals` |
| Accounts are merged by e-mail | accounts are (issuer, subject); nothing links automatically; member invitations refuse shared addresses | `test_shared_addresses_are_never_resolved_by_guessing` |
| A user raises their own role, or an administrator reads project data | roles change only through project owners; administrators have no project access | `test_users_cannot_raise_their_own_roles` |
| A planted or leftover session cookie survives sign-in (session fixation) | a completed sign-in ends the session the browser sent | `test_signing_in_ends_the_browsers_previous_session` |
| A leaver keeps access | `axiom-admin user-disable` ends every session and blocks sign-in; domain removal ends sessions on the next request | `test_disable_enable_and_revoke_with_the_cli`, `test_removing_a_domain_signs_its_users_out`, live `test_real_provider_admin_grant_and_disabled_accounts` |
| Sign-out leaves the provider session, so the next sign-in is silent | RP-initiated logout after Axiom's own sign-out; only an https `end_session_endpoint` | `test_sign_out_ends_the_session_and_offers_the_providers_page`, `test_provider_logout_can_be_off_or_absent`, live `test_real_provider_logout_ends_the_provider_session_too`, browser E2E |
| An old ID token is replayed into a new attempt, or a token without `kid` matches the wrong key | `iat` at most 10 minutes old and not in the future; no `kid` only with a single key | `test_tokens_issued_long_ago_or_in_the_future_are_refused`, `test_a_token_without_kid_needs_an_unambiguous_key` |
| Malformed provider answers or http endpoints | non-JSON or missing tokens refused; endpoints must be https | `test_malformed_provider_answers_are_refused`, `test_provider_endpoints_must_be_https` |
| Projects from local mode become reachable by the wrong person | they have no members (invisible to all, administrators included); only `axiom-admin project-owner`, and only for ownerless projects | `test_ownerless_projects_get_an_owner_only_through_the_cli`, `test_existing_accounts_get_no_rights_from_the_migration` |
| Audit events leak tokens or claims | events carry ids and reason codes only | `test_authentication_events_hold_no_tokens_or_claims` |

## Threats and controls (ADR-021, HTTPS and the reverse proxy)

| Threat | Control | Test |
| --- | --- | --- |
| Axiom is served over plain http | nginx port 80 only redirects to a fixed https address; the web server redirects GET/HEAD and refuses other methods unless the trusted proxy reports https | `test_http_is_redirected_to_the_canonical_https_address`, policy `redirects plain http GET and HEAD…`, `refuses http mutations…`, `proxy-hook.test.ts` |
| A misconfigured deployment falls back to http | both servers refuse a non-https or non-origin `AXIOM_PUBLIC_URL`; loopback http needs an explicit test switch; an https address needs a trusted proxy | `test_public_url_must_be_an_https_origin`, `test_loopback_http_needs_the_test_switch`, policy `requires an https origin…`, `fails every request when the configuration is unsafe` |
| Weak TLS or an unknown host name | TLS 1.2/1.3 with ECDHE AEAD suites only; unknown SNI refused at the handshake; mismatched Host closed | `test_tls_13_is_preferred_and_12_still_works`, `test_tls_below_12_is_refused`, `test_unknown_names_get_no_tls_handshake` |
| A client forges `X-Forwarded-For`, `-Proto`, `-Host`, `Forwarded` or `X-Axiom-Client-Ip` | nginx replaces or clears them all; the API ignores forwarding headers (uvicorn `proxy_headers=False`); redirects use only `AXIOM_PUBLIC_URL` | `test_forwarding_headers_cannot_be_spoofed`, `test_api_server_ignores_forwarded_headers`, policy `never redirects to a host taken from the request` |
| Metrics are read from the internet or through the browser path | nginx 404s `/api/v1/` and `/api/axiom/metrics` in any spelling; the BFF refuses the path; the metrics token must differ from the service token | `test_api_and_metrics_are_not_public`, policy `never proxies the metrics endpoint`, `test_metrics_token_must_differ_from_the_service_token` |
| Session cookies sent in clear or readable by scripts | https origin → `__Host-axiom_session; Secure; HttpOnly; SameSite=Lax; Path=/`; callbacks on the https origin | `test_https_deployment_uses_the_canonical_origin_and_secure_cookies` |
| Missing or duplicated security headers | HSTS, nosniff, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` once each (also on nginx errors); production CSP without eval or other origins | `test_security_headers_appear_exactly_once`, `security-headers.test.ts` |
| Oversized requests or slow clients tie up the server | body limit, header/body/upstream timeouts, per-address request and connection limits | `test_oversized_bodies_are_refused_before_the_upstream` |

## Threats and controls (ADR-020, backup encryption)

| Threat | Control | Test |
| --- | --- | --- |
| A stolen or leaked backup exposes all project data | the signed archive is encrypted (X25519 + HKDF-SHA256, AES-256-GCM in 64 KiB chunks) for a recipient whose private key is not on the server | `test_encrypted_backup_round_trip_and_fail_closed` (no zip readable without the key) |
| A compromised backup host decrypts old backups | hosts hold only the public key; every file has a fresh ephemeral key | `test_each_file_gets_a_fresh_key` |
| An encrypted backup is altered, truncated, reordered or extended | per-chunk authentication with the chunk number and a last-chunk flag in the nonce; the header is bound as associated data; nothing is restored unless all of it authenticates | `test_tampering_truncation_reordering_and_extension_are_detected`, `test_header_changes_are_detected` |
| Backups are silently written unencrypted | `AXIOM_BACKUP_ENCRYPTION=required` refuses before any work | `test_required_encryption_without_a_recipient_writes_nothing` |
| The wrong key is used, or the private key is overwritten | the recipient key id is checked first; `backup-keygen` never overwrites and writes owner-only files | `test_a_different_key_cannot_decrypt`, `test_identity_files_are_private_and_never_overwritten` |

## Threats and controls (P8.4, connectors and secrets)

| Threat | Control | Test |
| --- | --- | --- |
| A connection is pointed at internal services or cloud metadata (SSRF) | every resolved address checked; server mode refuses non-global addresses unless allow-listed; link-local refused in every mode; Axiom's own database, object store and API refused; IPv4-mapped IPv6 judged as IPv4; checked at creation and at every connection | `test_server_mode_refuses_private_and_metadata_addresses`, `test_allow_list_by_name_and_network`, `test_local_mode_allows_private_but_never_metadata_or_axiom_itself`, `test_connection_targets_are_checked_when_created` |
| DNS answers change between check and connect (rebinding) | Axiom connects to the checked address itself and hands the socket to the driver; REST URLs name the checked address, with the host name only in Host, SNI and the certificate check | mixed-answer case in the unit test; `test_tls_is_verified_against_the_host_name_while_pinned_to_the_address` |
| A REST API redirects or links elsewhere | redirects never followed; every page must keep the base URL's origin; no proxy variables | `test_pagination_styles_and_refusals` |
| A source floods Axiom | per-answer byte cap, page cap, row cap, timeouts | same test; `test_key_and_limit_checks` |
| Stored secrets read from the database or a backup | AES-256-GCM with a key outside the database; each ciphertext bound to its id and project; values never returned by the API | `test_secret_round_trip_binds_id_project_and_key`, `test_rest_source_loads_versions_idempotently` (secret absent from every answer and job record) |
| Job code (or a compromised job) reads other secrets | secrets table invisible to jobs; the runner decrypts only the job's connection secret after checking its project; key removed from the runner's environment and job settings | `test_every_table_has_a_scope_rule`; `test_load_in_the_sandboxed_job_process` |
| An editor sends a project's secret to a host they control | creating connections and secrets needs the owner role; every change is audited | RBAC route sweep in `test_server_mode.py` |
| A connector writes to the source | only catalogue queries and generated SELECTs of quoted names; PostgreSQL sessions read-only | `test_postgres_sessions_are_read_only` |
| Credentials leak in errors | driver errors mapped to fixed codes and messages; host and error numbers only | `test_errors_never_carry_the_password`, health-check test with a wrong password |
| A changed source silently changes meaning | drift report on every load; removed or retyped columns fail; strict policy available | `test_drift_policies`, `test_schema_drift_fails_the_load` |

## Threats and controls (P8.5, observability and signed outputs)

| Threat | Control | Test |
| --- | --- | --- |
| Logs leak data values, SQL or secrets | JSON lines carry fixed messages, ids and route templates; exceptions are logged as type and stack frames only, never their message; uvicorn access log (with query strings) off | `test_exception_message_is_not_logged`, `test_json_line_has_ids_and_fields` |
| Metrics reveal usage or configuration to outsiders | `/metrics` needs its own token (32+ characters, compared in constant time); 404 without it, also when no token is configured; not in the OpenAPI schema; labels are route templates, never ids | `test_ready_and_metrics` |
| Readiness answers leak internals | check names and booleans only | `test_ready_and_metrics`, `test_not_ready_reports_failed_check` |
| A report, export or backup is altered after it leaves Axiom | Ed25519 signatures over the exact bytes (sha256); `axiom-admin verify` and the API report signature, key trust and content separately | `test_report_renders_are_signed_and_verified`, `test_workflow_export_and_backup_signatures`, `test_zip_members`, `test_detached` |
| Someone re-signs altered content with their own key | the verdict requires a trusted key: this deployment's, or one listed in `AXIOM_SIGNING_TRUSTED_KEYS` / `--public-key` | `test_round_trip_and_tamper` (valid but untrusted) |
| A stored signature row is edited | signature no longer matches its statement | `test_report_renders_are_signed_and_verified` |
| Job code signs content it chose | jobs never hold the key (settings, environment, sandbox, invisible signatures table); the runner parent signs a run's report artifacts after the job | `test_every_table_has_a_scope_rule`, code review of `axiom_runner.worker` |
| A forged backup is restored | an invalid backup signature fails verify and restore; an untrusted or missing one is reported (`--require-signature` refuses it) | `test_workflow_export_and_backup_signatures` |
| Load exposes races between projects | multi-user load test on PostgreSQL + S3; it found and fixed a cross-project queue-number collision | `test_jobs_queued_from_job_code_get_a_global_queue_number`; CI load smoke |

## Threats and controls (ADR-027, production observability)

| Threat | Control | Test |
| --- | --- | --- |
| Logs leak secrets through extra fields, signed URLs, credentials in headers or URLs | fields with sensitive names are masked; signed-URL parameters, bearer/basic credentials and URL passwords are rewritten in every line; slow-statement logs carry type and duration only | `test_sensitive_field_names_are_masked`, `test_secret_shaped_text_is_masked_anywhere`, `test_redaction_keeps_ordinary_text`, `test_statements_are_timed_and_errors_counted` |
| A client forges a trace id to poison or confuse logs | only 32-hex ids (or a valid `traceparent`) are accepted, all-zero refused; otherwise a new id | `test_trace_id_comes_from_the_proxy_or_traceparent_or_is_new` |
| Metrics or the new series are read without authorisation | the same token-protected endpoint; the metrics token must differ from the service token; the scrape example reads it from a file; CI checks a wrong token is refused and the token is not logged | `test_metrics_stay_protected`, `scripts/ci-monitoring-e2e.sh` |
| Attacker-chosen text becomes metric labels (cardinality or injection) | auth reasons come from a fixed list (others fold into `other`), statement types from a fixed list, runner counter keys must match `^[a-z0-9_]{1,40}$` with finite non-negative values | `test_unknown_auth_reasons_are_folded`, `test_statement_type_vocabulary_is_fixed`, `test_forged_runner_stats_cannot_inject_series`, `test_runner_counters_from_the_database_are_checked` |
| A compromised worker role hides failures or fakes health | the worker role can write `runner_instances` only, not `ops_runs`; runner figures are treated as operational signals, not evidence; backup and audit status come from the admin commands | `pg_roles` grants; `test_every_table_has_a_scope_rule` |
| Slow or hanging dependencies hang health probes or exhaust threads | per-check timeout, at most 4 in-flight checks per dependency | `test_a_hanging_check_fails_within_the_timeout` |
| A failed backup or broken audit chain goes unnoticed | outcomes recorded and alerted (`AxiomBackupFailed`, `AxiomBackupTooOld`, `AxiomAuditChainBroken`, `AxiomAuditVerifyStale`); staleness alerts cover a failure that cannot reach the database | `test_backup_and_audit_results_are_exported`, promtool tests in `deploy/monitoring/prometheus/tests/` |

## Threats and controls (ADR-028, backups and disaster recovery)

| Threat | Control | Test |
| --- | --- | --- |
| A stolen archive is read | encrypted for an offline X25519 key (ADR-020); server mode refuses unencrypted backups; only ciphertext reaches the destination or the off-site bucket | `test_stolen_archive_is_ciphertext_and_tampering_is_refused_before_decryption`, `test_server_mode_refuses_unencrypted_backups_by_default`, `test_offsite_copies_are_encrypted_locked_verified_and_never_replaced` |
| A damaged, substituted or re-signed archive is restored | detached Ed25519 archive signature checked before decryption and bound to the inner manifest; inner signature and per-file sha256; restore requires a trusted, unrevoked key (`--allow-unsigned` is explicit and audited) | `test_swapped_or_foreign_signatures_are_refused`, `test_unsigned_archives_need_explicit_permission_and_old_signed_ones_still_restore`, `test_verify_detects_tampering_and_restore_refuses_unsafe` |
| A crafted zip writes outside the target or hides content | path containment; duplicate names, links, directories, devices, encrypted members and unknown compression refused before anything is written; oversize members refused while reading | `test_unsafe_zip_members_are_refused` |
| Plaintext is left behind after a crash | private 0700 staging under `AXIOM_BACKUP_WORK_DIR`, removed on success, failure and SIGTERM; stale runs swept. Deletion is an ordinary unlink (see open item 1) | `test_archives_are_never_overwritten_and_staging_is_private` |
| A backup is overwritten, or deleted by ransomware or a compromised admin | no-clobber publish, read-only archives; off-site copies never replaced, under S3 Object Lock read back after upload; write-only credentials on backup hosts | `test_archives_are_never_overwritten_and_staging_is_private`, `test_offsite_copies_are_encrypted_locked_verified_and_never_replaced`, the live drill (locked-version deletion refused by the storage) |
| A restore "succeeds" into a broken deployment | schema, reference, audit-chain, count and object-checksum checks; `restore_check_failed` otherwise | `test_recovery_check_finds_missing_and_corrupt_objects_and_broken_references`, `test_disaster_recovery_drill_from_a_locked_offsite_copy` |
| Backup or restore activity goes unnoticed | audit events with operator and host for backup, verify, restore, push, prune and recovery checks; `ops_runs` outcomes and alerts | `test_backup_restore_verify_and_prune_are_audited`, `test_failed_backup_is_recorded_and_audited`, promtool tests |

## Threats and controls (ADR-029, audit tamper evidence)

| Threat | Control | Test |
| --- | --- | --- |
| A user, job or the application role edits or deletes audit history | no API path writes audit rows; the app role has only `SELECT, INSERT`; the worker role none; triggers refuse `UPDATE`, `DELETE`, `TRUNCATE` even for the owner | `test_audit_tables_are_append_only_even_for_the_owner`, `test_postgres_hardening.py` (app role refusals) |
| An event is edited, removed or reordered | hash chain over canonical JSON; verification reports every break by kind | `test_modified_missing_and_reordered_events_are_detected` |
| The database owner rewrites the whole chain, or cuts off its tail | checkpoints signed with a separate key (refused if equal to the API's), copied to a separate bucket under Object Lock; `history_rewritten`, `truncated`, `checkpoint_deleted` | `test_external_checkpoints_reveal_truncation_and_a_replaced_chain`, the live SeaweedFS test |
| A broken chain is signed and so "blessed" | the checkpoint verifies the chain since the last trusted checkpoint and refuses (`audit_chain_broken`) | `test_checkpoint_refuses_to_sign_a_broken_chain_and_copies_catch_up` |
| Verification depends on the application it checks | exports verify offline, and `scripts/audit_verify_standalone.py` needs only `cryptography` | `test_exports_verify_offline_and_with_the_standalone_script` |
| Exports or reports are altered or overwritten | owner-only files, never overwritten; reports signed with the audit key | `test_signed_verification_reports_are_private_and_never_overwritten` |
| Retention destroys evidence | purge only past a trusted checkpoint kept externally with its segment; minimum 30 days; dry run by default; audited | `test_purge_removes_only_old_events_kept_externally` |
| A security-sensitive action leaves no trace | every admin command classified; data reads, lock-outs, migrations audited with operator and host; secrets masked | `test_every_admin_command_is_read_only_or_audited`, `test_data_read_routes_exist_and_admin_events_name_the_operator`, `test_rate_limits.py` |
| Tampering goes unnoticed | `AxiomAuditChainBroken`, `AxiomAuditCheckpointFailed`, `AxiomAuditCheckpointTooOld`, `...NeverRun` | promtool tests |

## Open items (must be closed before an internet deployment)

1. **Backup encryption** (closed for the archive by ADR-020 and ADR-028; server mode refuses unencrypted backups unless `AXIOM_BACKUP_ENCRYPTION=off`): archives are encrypted for an offline X25519 key. Open: local mode still writes unencrypted archives with `auto` and no recipient; custody of the private key is the operator's; backup, verify and restore stage plaintext in a private work directory that is removed with an ordinary delete, so on SSDs and copy-on-write filesystems it should be an encrypted volume; geo-separation of the off-site bucket and the AWS policies in `deploy/backup/aws/` are the operator's and were not tested against AWS; there is no point-in-time recovery; database storage encryption and the encryption of database snapshots and WAL archives are the database operator's job (requirements in `docs/deployment/postgresql.md`); S3 server-side encryption is checked against SeaweedFS SSE-S3 and a stub for SSE-KMS (ADR-024); objects stored before encryption was configured are re-encrypted only when reused.
2. **Worker isolation limits (P8.3):**
   - All pools share one database role and one bucket. Since ADR-023 that is the worker role, which cannot see users, sessions, memberships, the audit trail or copilot conversations. A compromised job can still read and change every project's job tables (including encrypted connector secrets) and artifact content with those credentials; the project scope runs inside the job and does not stop that. Per-pool database roles with row-level security keyed on the role (design in ADR-023) and per-pool bucket credentials are not implemented. Bucket keys are global content addresses shared across projects (ADR-024), so the bucket cannot separate projects or pools; that needs a storage-layout change (owner decision).
   - Pools are as separate as their OS users and homes (ADR-026 provisions one of each per pool and the runner checks the home); projects in the same pool share the pool's user, blob cache and credentials, so a job with native code execution can read other projects' content in its pool.
   - Windows runners have no file or network sandbox, only the one-process limit; server mode refuses them (ADR-026).
   - The kernel is shared by every pool: a kernel exploit escapes Landlock, seccomp and cgroups. A VM per pool, or gVisor/Kata/Firecracker, is the next step for deployments that need it (not tested).
   - UDP and destination addresses are restricted only by the unit's `IPAddressAllow=` or the host firewall (ADR-026); Axiom checks neither.
   - Per-job memory is limited by the kernel only with a delegated cgroup (`Delegate=memory`, `AXIOM_JOB_CGROUP=required`, ADR-018). The `RLIMIT_AS` fallback limits address space, not memory use, and is not suitable for shared servers.
3. **Connector limits (P8.4):**
   - SQL Server does not enforce read-only sessions; the read-only login is the control.
   - DNS lookups use UDP, which Landlock does not restrict; the address check happens in Python before connecting.
   - A connector job can reach any host on the source's port. Landlock filters ports, not addresses; the address check runs inside the job.
   - The secrets key protects stored secrets only while it is kept apart from the database and backups.
   - No change data capture: incremental loads do not see deleted rows.
4. **Rate limiting** (partly closed by ADR-019): Axiom limits each signed-in user and each client address on sign-in, and locks an address out after repeated failed sign-ins. Open: the limits are per API process (several processes multiply them); unauthenticated requests other than sign-in are limited only by the reverse proxy; account lock-out is the identity provider's job; without `AXIOM_TRUSTED_PROXY_HOPS` all clients share one sign-in budget.
5. **Audit integrity against the operator** (narrowed by ADR-029): triggers refuse changes even by the owner, and hourly checkpoints signed with a separate key and copied to an Object Lock bucket reveal a rewritten, truncated or replaced chain. Open: events after the last checkpoint can be removed undetected until the next one (RPO of evidence: the checkpoint interval); whoever controls the database, the audit key and the bucket account together can rewrite history undetectably, so those must be held by different people; on a single machine, root can read the audit key; the AWS policies in `deploy/audit/aws/` were not tested against AWS; checkpoint times are the host's clock, not a trusted timestamp.
6. **Audit completeness:** events for allowed changes are written after the change commits; a crash in between loses the event (failures are counted and alerted). Local mode records only CLI events. Failed service-token checks and per-user rate-limit refusals are metrics, not events. Runner and scheduler actions are recorded in job tables and logs, not the audit trail.
7. **Single sign-out** (narrowed by ADR-022): signing out of Axiom ends its session (or every session) and then sends the browser to the provider's sign-out page (RP-initiated logout). Open: no back-channel or front-channel logout, so an account disabled or deleted at the provider keeps its Axiom sessions until they idle out or expire, unless an operator runs `axiom-admin user-disable`; no `id_token_hint` (ID tokens are not stored), so providers may ask to confirm; providers without `email_verified` (Microsoft Entra ID, untested) cannot use the domain or administrator lists.
8. **HSTS and TLS settings** (narrowed by ADR-021): a tested nginx configuration ships in `deploy/nginx`. The web server refuses requests that did not arrive over https through the trusted proxy, and sends HSTS. Both servers refuse a non-https public URL. Open: Axiom cannot check the TLS settings of a proxy it does not ship (other proxies, cloud load balancers); certificates, DNS and HSTS preload are the operator's; there is no TLS between the proxy and the web server, so they must share a host or a private network.
9. **Load evidence is limited:** one computer, up to 50 simulated users, the API without the BFF or a proxy, and a short Linux run in CI ([deployment review](../deployment/server-review.md#load-evidence-this-computer)). Abuse testing (hostile clients, very large audit logs, slow-request attacks) has not been done.
10. **Key custody** (narrowed by ADR-025): keys come from the operator's secret manager in server mode (`_FILE` delivery), rotate without data loss, can be revoked (signing) and escrowed separately. Open: no HSM or KMS-backed signing or envelope encryption, so anyone who can read a host's environment or secret files can sign as the deployment or decrypt connector secrets with a database copy; secrets are read at start-up (rotation needs a restart); log redaction matches exact values only; Windows key-file ACLs are not checked; `signed_at` is the host's clock, not a trusted timestamp.
11. **Metrics token** is a shared bearer secret; scrape over a private network or TLS.

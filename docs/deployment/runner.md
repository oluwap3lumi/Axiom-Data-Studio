# Production job runners (ADR-026)

How to run Axiom's job runners on Linux for a multi-user deployment, what isolates a job,
and what does not. Read with [ADR-026](../adr/ADR-026-job-execution-hardening.md), the
[threat model](../security/multi-user-threat-model.md) and the
[server deployment review](server-review.md).

## 1. What a job is, and the threat

A job runs Axiom's own handlers (import, profiling, quality rules, analyses, model training
and prediction, workflows, reports, read-only connectors) on data users supply. Axiom does
**not** run user-written Python, R or shell code (AGENTS.md: no arbitrary code execution in
the MVP), so a "hostile job" means:

- **Hostile input that exploits a parser or native library** (CSV/Excel/Parquet readers,
  DuckDB, Arrow, scikit-learn) and gains code execution inside the job process. From there
  it may try to read host secrets or other projects' files, call out to the network or the
  cloud metadata service, start programs, attack the kernel, or attack other processes.
- **Hostile input that exhausts resources**: memory, CPU, disk, processes or threads, time.

Adding user code execution later would need a stronger boundary than this guide describes
(a VM or a user-space kernel per job, see §7).

## 2. The layers

Every job runs in its own process (`AXIOM_JOB_ISOLATION=process`), started by the runner,
inside these layers. Each run's `resource_usage` records what was actually applied.

| Layer | What it enforces | What it does not cover |
| --- | --- | --- |
| Project scope (P8.3) | job sessions and the artifact store see only the job's project | not a defence once native code runs: the job holds the pool's credentials |
| Landlock (kernel, P8.3) | files: read the runtime, system libraries and an allowlist of `/etc` entries; write only the job's staging directory and the blob cache; no execution; TCP only to the database and object-store ports (ABI 4, kernel 6.7+); no listening; signals and abstract sockets scoped (ABI 6, kernel 6.12+) | `fork()`, UDP, destination addresses, connecting to pathname Unix sockets, other threads that already exist |
| seccomp-bpf (kernel, ADR-026) | no new processes (`fork`, `vfork`, non-thread `clone`), no namespaces, no `ptrace` or cross-process memory access, no mounts, `bpf`, `perf_event_open`, keyrings, modules, `io_uring`, file handles; sockets only IPv4/IPv6; applied to every thread | destination addresses; it cannot read memory, so `clone3` is refused with `ENOSYS` (threads fall back to `clone`) |
| Process hardening (ADR-026) | not dumpable (other processes of the same user cannot read its memory via `/proc`), no core dumps, `no_new_privs`, file size limit (`RLIMIT_FSIZE`), dies with the runner (`PR_SET_PDEATHSIG`) | |
| Job cgroup (ADR-018, ADR-026) | `memory.max` (no swap; an OOM kill stops the whole job), `pids.max` (threads and processes), `cpu.max`; accounting; `cgroup.kill` on timeout or cancellation | disk space (see the next row) |
| Runner (ADR-026) | wall-clock timeout and forced cancellation (kills the job's cgroup); staging size checked every heartbeat (`AXIOM_JOB_DISK_MB`); staging removed after every job, and staging of a runner that died is removed by the next one; at most `AXIOM_MAX_JOBS_PER_PROJECT` running jobs per project in a pool; the job's sandbox report is checked before its result is accepted | |
| systemd unit (ADR-026) | dedicated user, `NoNewPrivileges`, no capabilities, read-only system, hidden `/home`, private `/tmp` and `/dev`, other users' processes invisible, kernel tunables/modules/logs protected, a system-call allowlist, `RestrictAddressFamilies`, `IPAddressDeny=any` + allowlist (UDP included, for the runner and every job), pool-wide `MemoryMax`, `TasksMax`, `CPUQuota` | the kernel itself |
| Pool user and home (ADR-026) | each pool has its own OS user and `AXIOM_HOME` (mode 0700): one pool's jobs cannot open another pool's files, processes or sockets | the database and the bucket, which every pool shares (§6) |
| Host firewall (optional, `deploy/runner/nftables-axiom-pools.nft`) | per-user egress rules, metadata addresses refused | |

### What Landlock alone does not give, and what fills each gap

| Gap in Landlock | Filled by |
| --- | --- |
| `fork()` / fork bombs | seccomp (no new processes) + `pids.max` per job + `TasksMax` per pool |
| UDP, and TCP to any address on an allowed port | `IPAddressDeny=`/`IPAddressAllow=` in the unit (cgroup BPF), or nftables by user |
| cloud metadata endpoints (169.254.169.254, fd00:ec2::254) | the same network rules; Landlock allows port 80 only when S3 uses instance-role credentials |
| connecting to pathname Unix sockets (Docker, containerd, ...) | seccomp refuses Unix sockets unless the database uses one; the pool user is in no `docker` group; `axiom-runner --check` refuses an accessible container socket |
| threads that existed before the sandbox | the sandbox is applied while the job process has one thread (and refuses otherwise); seccomp uses `TSYNC` |
| other processes of the same user | not dumpable; Landlock grants `/proc/self` only; `ProtectProc=invisible`; seccomp refuses `ptrace` |
| kernel attack surface (namespaces, `bpf`, `io_uring`, `perf_event_open`, keyrings) | seccomp, plus the unit's `RestrictNamespaces` and `SystemCallFilter` |
| memory, CPU, disk, time | cgroups, the runner's watchdog and timeout |
| privilege escalation through set-uid programs | `no_new_privs` (Landlock needs it anyway), no execution, `RestrictSUIDSGID` |

## 3. Host requirements

- Linux x86_64 or aarch64 with cgroup v2 (unified hierarchy).
- Kernel 6.7 or later for Landlock TCP rules (`AXIOM_JOB_NETWORK=landlock`, the default);
  6.12 or later to also scope signals. On 5.19–6.6, `AXIOM_JOB_NETWORK=host` is required and
  the host firewall becomes the only network control for jobs.
- systemd 250 or later (the unit uses the `%d` credentials specifier).
- Python and Axiom installed outside `/home` (the unit hides `/home`), for example
  `/opt/axiom`, owned by root and not writable by pool users.

Tested: the GitHub Actions Ubuntu runner (kernel 7.0, systemd 259) runs the shipped unit and
a real job (`scripts/ci-runner-service.sh`); Debian 12 in Docker on kernel 6.18 runs the
sandbox tests as an unprivileged user; `systemd-analyze verify` passes on systemd 252.

## 4. Deployment procedure

1. **Install Axiom** (as root):
   ```bash
   install -d -m 0755 /opt/axiom
   UV_PYTHON_INSTALL_DIR=/opt/axiom/python UV_PROJECT_ENVIRONMENT=/opt/axiom/venv \
     uv sync --locked --no-dev --no-editable --python-preference only-managed
   chown -R root:root /opt/axiom && chmod -R a+rX,go-w /opt/axiom
   ```
2. **Provision each pool** (one OS user and `AXIOM_HOME` per pool):
   ```bash
   bash deploy/runner/provision-pool.sh --pool default --install-unit
   bash deploy/runner/provision-pool.sh --pool secure
   ```
   The script refuses a pool user in a host-control group and an existing home owned by
   another user. `--dry-run` prints the commands.
3. **Configure**: `/etc/axiom/runner.env` (shared) and `/etc/axiom/pools/<pool>.env`
   (overrides), from `deploy/runner/*.env.example`. Put secrets in files under
   `/etc/axiom/credentials` (root, 0600) and enable the matching `LoadCredential=` lines
   (ADR-025). A runner needs the database URL (worker role), S3 credentials, the connector
   key (connector jobs) and the signing key (signs run outputs); never the OIDC client
   secret, metrics token or service token.
4. **Network allowlist**: `systemctl edit axiom-runner@<pool>`:
   ```ini
   [Service]
   IPAddressAllow=10.0.10.5/32 10.0.10.6/32
   ```
   (database, object store, DNS resolver; `localhost` is allowed by the unit for
   systemd-resolved). Do not allow `169.254.0.0/16`. Optionally load the nftables example
   too. With S3 instance-role credentials the metadata service must stay reachable: prefer
   per-pool access keys delivered as files.
5. **Limits**: `AXIOM_MAX_CONCURRENT_JOBS × AXIOM_JOB_MEMORY_MB + 512 MiB ≤ MemoryMax` and
   `slots × AXIOM_JOB_MAX_TASKS + 64 ≤ TasksMax`; `CPUQuota` at least `slots × AXIOM_JOB_CPUS`.
   Put `/var/lib/axiom` on its own filesystem (or use XFS project quotas per pool) so disk
   use by one pool cannot fill the system disk.
6. **Check, then start**:
   ```bash
   systemctl enable --now axiom-runner@default
   journalctl -u axiom-runner@default
   ```
   The unit runs `axiom-runner --check` in `ExecStartPre` (inside the unit, so the cgroup
   and limit checks see the real service) and the start fails with the JSON report if a
   check fails; in server mode the runner repeats the checks itself. Running
   `axiom-runner --check` by hand as the pool user is useful too, but outside the unit the
   cgroup checks fail. Expect the log line
   `runner … started (pool=default, isolation=process, sandbox=required/full, …,
   enforcement=hard: cgroup v2 memory.max …)`.
7. **Verify a job**: run any import and read its run's `resource_usage`: `sandbox.mechanism`
   starts with `landlock`, `sandbox.system_calls.mechanism` with `seccomp-bpf`, and
   `cgroup.limits` lists `memory.max`, `pids.max` and `cpu.max`.

### Host checks (`axiom-runner --check`)

`user` (not root), `capabilities` (none), `groups` (no docker, lxd, libvirt, sudo, wheel,
adm, disk, kvm, shadow, systemd-journal), `host_sockets` (no accessible container or VM
socket), `no_new_privileges` (warning only), `home` (owned by the runner's user, no group
or other access), `pool_home` (the `.axiom-pool` marker names this pool; written at first
start), `landlock`, `job_network`, `seccomp`, `cgroup` (memory, pids and cpu controllers
delegated), `service_memory` and `service_tasks` (the unit's limits hold every slot).

## 5. Operations

- **Restart**: the controls are applied to every job process from the unit and the
  settings; nothing depends on the runner's memory. A restarted runner sweeps job cgroups and
  staging left by its predecessor and marks its jobs `interrupted` once their lease expires.
- **Cancellation and timeouts**: cancel requests are sent to the job, which is killed
  (`cgroup.kill`) after a grace period (10 s); timeouts kill at once.
- **Upgrade**: stop the pool's unit, install the new code, `axiom-runner --check`, start.
- **Remove a pool**: move its projects (`axiom-admin set-pool`), stop and disable the unit,
  then delete `/var/lib/axiom/pools/<pool>` and the user.
- **Rollback**: the previous release's runner ignores the new settings. To roll back only
  this hardening, keep the previous unit file; the job sandbox from P8.3 still applies. Do
  not roll back by setting `AXIOM_ALLOW_UNSANDBOXED_JOBS` (test suites only).

## 6. What this does not isolate

- **The kernel** is shared with every pool. A kernel exploit escapes all of the above. Keep
  the kernel patched; for higher assurance give each pool its own VM, or run runners under
  gVisor, Kata Containers or Firecracker (not tested by Axiom).
- **Projects in the same pool** share the pool's OS user, blob cache, database role and
  bucket credentials. A job that gains native code execution can read other projects'
  content in its pool: the project scope runs inside the job. Put projects that must not
  see each other's data in different pools.
- **Pools** still share the database (worker role) and the bucket (ADR-023, ADR-024): a
  compromised job can read and change other pools' job tables and stored content with those
  credentials. Per-pool database roles with row-level security and per-pool object
  namespaces are designed but not implemented (threat model, open item 2).
- **Windows runners** have no file or network sandbox (one process per job only) and fail
  the host checks; server mode refuses them.
- `AXIOM_JOB_NETWORK=host` and the firewall rules are not verified by Axiom.

## 7. Settings (ADR-026)

| Variable | Default | Meaning |
| --- | --- | --- |
| `AXIOM_JOB_MAX_TASKS` | 128 | `pids.max` of each job (threads + processes), at least 16 |
| `AXIOM_JOB_CPUS` | `AXIOM_DUCKDB_THREADS` | `cpu.max` of each job in CPUs (`0` = the default) |
| `AXIOM_JOB_DISK_MB` | 10240 | staging bytes per job and the largest file, at least 64 |
| `AXIOM_MAX_JOBS_PER_PROJECT` | slots − 1 (min 1) | running jobs per project in a pool |
| `AXIOM_JOB_NETWORK` | `landlock` | `landlock` needs Landlock ABI 4; `host`: the host firewall restricts jobs |
| `AXIOM_ALLOW_UNSANDBOXED_JOBS` | off | test suites only: lets server mode run jobs inline or without the sandbox |

Server mode requires `AXIOM_JOB_ISOLATION=process`, `AXIOM_JOB_SANDBOX=required` and
`AXIOM_JOB_CGROUP=required`; `AXIOM_JOB_CGROUP=required` needs the memory, pids and cpu
controllers.

# ADR-026: Job execution hardening for production multi-user workloads

- Status: accepted (2026-12-31)
- Extends: ADR-006 (execution hardening), ADR-015 (worker pools and job sandbox), ADR-018 (job memory cgroups), ADR-025 (secrets)
- Guide: [docs/deployment/runner.md](../deployment/runner.md)

## Context

Jobs process untrusted files and parameters with native libraries (DuckDB, Arrow, Excel and
CSV readers, scikit-learn). Axiom runs no user code, but a crafted input that exploits a
library gives an attacker code execution inside a job process. The P8.3 sandbox used
Landlock for files, program execution and TCP ports, and ADR-018 added per-job memory
cgroups. A review of that design against a multi-user threat model found:

1. **Landlock restricts only the calling thread.** The job process started its cancellation
   listener thread before applying the sandbox, so one thread of every job stayed
   unrestricted. A memory-corruption exploit can redirect any thread.
2. **Landlock does not restrict `fork()`**, UDP, destination addresses, connections to
   pathname Unix sockets (container engine sockets), `ptrace`, namespaces or other kernel
   interfaces.
3. **Only memory was limited per job**: no task, CPU or disk limits, so a thread bomb, a
   busy loop or a disk-filling job affected every other job of the pool and the host.
4. **Production did not require the sandbox**: `AXIOM_JOB_SANDBOX=auto` was the default in
   server mode, and nothing checked the runner's OS user, capabilities, groups or home.
5. **Cleanup**: staging of a runner that died stayed for 24 hours; a job could make its
   staging unremovable (`chmod 000`); job cgroups of a dead runner were not swept.
6. **Fairness**: one project's queued jobs could take every slot of its pool.
7. **`/etc` was granted whole**, including other software's configuration.

## Decision

- **seccomp-bpf filter** (`axiom_runner/seccomp.py`, no new dependency) installed with
  `SECCOMP_FILTER_FLAG_TSYNC` on every thread after Landlock: no new processes (`fork`,
  `vfork`, `clone` without `CLONE_THREAD` or with namespace flags; `clone3` returns `ENOSYS`
  because its flags are in memory seccomp cannot read, and the C library falls back to
  `clone` for threads), no `execve`, `ptrace`, `process_vm_*`, `pidfd_getfd`, mounts, `chroot`,
  namespaces, `bpf`, `perf_event_open`, keyrings, modules, `kexec`, `reboot`, swap, quotas,
  clock changes, `userfaultfd`, `io_uring`, file handles, `fanotify`, `personality`, port
  I/O, `socketpair`; sockets only AF_INET/AF_INET6 (AF_UNIX when the database uses a Unix
  socket). x86_64 and aarch64 tables, checked against the kernel headers; the x32 ABI and
  foreign architectures are refused. Denied calls return `EPERM`, not a kill.
- **Single-threaded sandboxing**: the job process applies Landlock and seccomp before any
  other thread exists (the cancellation listener starts afterwards) and refuses if
  `/proc/self/task` shows more than one thread.
- **Process hardening**: `PR_SET_DUMPABLE=0`, `RLIMIT_CORE=0`, `RLIMIT_FSIZE` = the disk limit.
- **`/etc` allowlist** (certificates, name resolution, time zone, loader cache, passwd/group,
  MIME types, os-release).
- **Job cgroups get `pids.max` and `cpu.max`** (`AXIOM_JOB_MAX_TASKS`, `AXIOM_JOB_CPUS`) when
  the controllers are delegated; `AXIOM_JOB_CGROUP=required` needs memory, pids and cpu.
  Accounting (`cpu.stat`, `pids.peak`, `pids.events`) goes into `resource_usage.cgroup`.
- **Disk**: the runner measures the job's staging (allocated blocks, links not followed)
  every heartbeat and kills the job above `AXIOM_JOB_DISK_MB` (`disk_limit_exceeded`).
- **Production profile**: server mode requires `AXIOM_JOB_ISOLATION=process`,
  `AXIOM_JOB_SANDBOX=required` and `AXIOM_JOB_CGROUP=required` (settings validation), and the
  runner refuses to start unless its host checks pass (`axiom_runner/hardening.py`, also
  `axiom-runner --check`): not root, no capabilities, no host-control groups, no accessible
  container/VM socket, a private `AXIOM_HOME` owned by the runner and claimed by its pool
  (`.axiom-pool`), Landlock (ABI 4 unless `AXIOM_JOB_NETWORK=host`), a seccomp architecture,
  delegated memory/pids/cpu controllers, and service `MemoryMax`/`TasksMax` that hold every
  slot. With `required`, a job result is accepted only if the job's own report shows
  Landlock and seccomp. `AXIOM_ALLOW_UNSANDBOXED_JOBS=1` exists for test suites only.
- **Cleanup**: staging directories carry an owner record outside staging
  (`<home>/staging-owners`, not writable by jobs); the next runner removes staging of dead
  runners on the same host. Staging removal restores owner permissions a job removed and
  never follows links. Leftover job cgroups are killed and removed at start.
- **Fairness**: `claim_next(per_project=…)` skips projects with `AXIOM_MAX_JOBS_PER_PROJECT`
  running jobs in the pool (default: slots − 1, at least 1); on PostgreSQL claims of a pool are
  serialised with a transaction-scoped advisory lock so the count cannot be raced.
- **Deployment artifacts**: `deploy/runner/axiom-runner@.service` (one instance per pool,
  `Delegate=memory pids cpu`, `MemoryMax`, `TasksMax`, `CPUQuota`, systemd sandboxing,
  `IPAddressDeny=any` + allowlist, `ExecStartPre=axiom-runner --check`),
  `provision-pool.sh` (user, group, home, configuration, unit), environment examples and an
  nftables egress example. CI runs the unit under real systemd with a real job.

## Consequences

- Breaking: server mode refuses `AXIOM_JOB_SANDBOX` other than `required`, `AXIOM_JOB_CGROUP`
  other than `required` and inline jobs; production runners must be Linux with a delegated
  cgroup offering memory, pids and cpu, and kernel 6.7+ (or `AXIOM_JOB_NETWORK=host`).
- Breaking: `AXIOM_JOB_CGROUP=required` now also needs the pids and cpu controllers.
- With more than one slot, one project gets at most slots − 1 of them by default.
- Jobs cannot use `subprocess`, `multiprocessing` or `os.fork` (already impossible to `exec`
  since P8.3); libraries that try get `EPERM`. Joblib/loky process pools are unavailable.
- Isolation between projects of the same pool, and between pools at the database and bucket
  level, is unchanged (see the guide §6). The kernel is shared.

## Alternatives considered

- **Containers per job (Docker/Podman), bubblewrap, nsjail, Firejail**: stronger namespace
  isolation, but each adds a privileged or set-uid component or a daemon socket to the
  host, a new dependency and a packaging story per distribution. Recorded as the next step
  for deployments that need more (with gVisor, Kata or Firecracker for a separate kernel).
- **libseccomp bindings**: a native dependency; the filter is small enough to build and test
  as plain BPF, including a pure interpreter for the unit tests.
- **RLIMIT_NPROC** for fork bombs: counts every process of the user (the whole pool), so it
  cannot be a per-job limit; seccomp plus `pids.max` are.
- **Killing on a denied system call**: clearer evidence, but a library probing a call would
  crash the job instead of getting an error.

## References

- Landlock: https://docs.kernel.org/userspace-api/landlock.html
- seccomp filters: https://docs.kernel.org/userspace-api/seccomp_filter.html
- cgroup v2 (memory, pids, cpu controllers, delegation): https://docs.kernel.org/admin-guide/cgroup-v2.html
- systemd sandboxing: https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html
- systemd resource control and IP filtering: https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html
- nftables: https://wiki.nftables.org/

#!/usr/bin/env bash
# CI only (ADR-018): run a command with a delegated cgroup v2 subtree for job memory limits.
#
# Creates /sys/fs/cgroup/axiom-ci owned by the current user, moves this shell (and so the
# command) into axiom-ci/runner, and points AXIOM_JOB_CGROUP_ROOT at axiom-ci/jobs. This is
# the layout a systemd service with Delegate=yes gets; see docs/deployment/server-review.md.
# Usage: bash scripts/ci-job-cgroup.sh uv run --locked pytest
set -euo pipefail

mount=/sys/fs/cgroup
base="$mount/axiom-ci"
if [ ! -f "$mount/cgroup.controllers" ]; then
  echo "no cgroup v2 hierarchy at $mount" >&2
  exit 1
fi
if ! grep -qw memory "$mount/cgroup.subtree_control"; then
  echo "+memory" | sudo tee "$mount/cgroup.subtree_control" >/dev/null
fi
sudo mkdir -p "$base"
echo "+memory" | sudo tee "$base/cgroup.subtree_control" >/dev/null
sudo mkdir -p "$base/runner" "$base/jobs"
sudo chown -R "$(id -u):$(id -g)" "$base"
echo $$ | sudo tee "$base/runner/cgroup.procs" >/dev/null
export AXIOM_JOB_CGROUP_ROOT="$base/jobs"
echo "job cgroups: $AXIOM_JOB_CGROUP_ROOT (controllers: $(cat "$base/jobs/cgroup.controllers"))"
exec "$@"

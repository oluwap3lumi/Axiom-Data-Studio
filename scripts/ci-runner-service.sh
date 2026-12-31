#!/usr/bin/env bash
# CI only (ADR-026): install Axiom like a production host, provision a worker pool with the
# shipped script, run the shipped systemd unit, push a real job through it and check the
# network controls. Run as root on a disposable Linux CI machine with systemd and uv:
#   sudo env "PATH=$PATH" bash scripts/ci-runner-service.sh
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
pool=default
user="axiom-pool-$pool"
unit="axiom-runner@$pool"

echo "kernel $(uname -r); $(systemctl --version | head -1)"
echo "::group::install /opt/axiom (outside /home, which the unit hides)"
install -d -m 0755 /opt/axiom
UV_PYTHON_INSTALL_DIR=/opt/axiom/python UV_PROJECT_ENVIRONMENT=/opt/axiom/venv \
  uv sync --locked --no-editable --python-preference only-managed --project "$repo"
install -d -m 0755 /opt/axiom/ci
install -m 0644 "$repo/scripts/ci_runner_service_job.py" /opt/axiom/ci/
chown -R root:root /opt/axiom
chmod -R a+rX,go-w /opt/axiom
echo "::endgroup::"

echo "::group::provision the pool with deploy/runner/provision-pool.sh"
bash "$repo/deploy/runner/provision-pool.sh" --pool "$pool" --dry-run
bash "$repo/deploy/runner/provision-pool.sh" --pool "$pool" --install-unit
bash "$repo/deploy/runner/provision-pool.sh" --pool "$pool"  # idempotent
stat -c '%U %a %n' "/var/lib/axiom/pools/$pool" /etc/axiom/runner.env "/etc/axiom/pools/$pool.env"
# Local mode for CI (no identity provider): the runner's host checks still run in
# ExecStartPre, and the unit's sandbox, limits and network rules are the shipped ones.
cat > /etc/axiom/runner.env <<'EOF'
AXIOM_DUCKDB_THREADS=2
AXIOM_JOB_MEMORY_MB=1024
AXIOM_JOB_TIMEOUT_S=300
EOF
chmod 0600 /etc/axiom/runner.env
systemd-analyze verify "/etc/systemd/system/$unit.service"
echo "::endgroup::"

echo "::group::start $unit"
if ! systemctl start "$unit"; then
  journalctl -u "$unit" --no-pager | tail -60
  exit 1
fi
for _ in $(seq 1 30); do
  journalctl -u "$unit" --no-pager | grep -q "runner .* started" && break
  sleep 1
done
journalctl -u "$unit" --no-pager | tail -40
systemctl is-active "$unit"
systemctl show "$unit" -p User -p MemoryMax -p TasksMax -p Delegate -p DelegateControllers \
  -p NoNewPrivileges -p IPAddressDeny
if journalctl -u "$unit" --no-pager | grep -q "falls back to RLIMIT_AS"; then
  echo "the service did not get its delegated cgroup" >&2
  exit 1
fi
echo "::endgroup::"

echo "::group::a real import job through the service"
sudo -u "$user" env AXIOM_HOME="/var/lib/axiom/pools/$pool" AXIOM_WORKER_POOL="$pool" \
  HOME=/nonexistent /opt/axiom/venv/bin/python -I /opt/axiom/ci/ci_runner_service_job.py
echo "::endgroup::"

echo "::group::network: systemd IPAddressDeny and the nftables example"
probe='import socket,sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5).close()
    print("connected"); sys.exit(1)
except OSError as e:
    print("refused:", e)'
# The unit's IPAddressDeny=any + IPAddressAllow=localhost, in a transient service as the pool user.
systemd-run --wait --pipe --quiet --uid="$user" -p IPAddressDeny=any -p IPAddressAllow=localhost \
  /opt/axiom/venv/bin/python -I -c "$probe" 1.1.1.1 443
command -v nft >/dev/null || { apt-get update -qq && apt-get install -y -qq nftables; }
nft -c -f "$repo/deploy/runner/nftables-axiom-pools.nft"
nft -f "$repo/deploy/runner/nftables-axiom-pools.nft"
trap 'nft delete table inet axiom_pools 2>/dev/null || true' EXIT
for target in "169.254.169.254 80" "1.1.1.1 443" "127.0.0.1 22"; do
  # shellcheck disable=SC2086
  sudo -u "$user" /opt/axiom/venv/bin/python -I -c "$probe" $target
done
python3 -c 'import socket; socket.create_connection(("1.1.1.1", 443), timeout=5).close()'
echo "other users are not affected"
echo "::endgroup::"

systemctl stop "$unit"
echo "runner service: ok"

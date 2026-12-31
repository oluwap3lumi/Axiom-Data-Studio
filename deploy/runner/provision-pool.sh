#!/usr/bin/env bash
# Provision one Axiom worker pool on a Linux host (ADR-026). Run as root. Idempotent.
#
#   provision-pool.sh --pool NAME [--install-unit] [--dry-run]
#
# Creates, for pool NAME:
#   * the system user and group axiom-pool-NAME (no login shell, no home directory, no
#     password) and refuses to continue if that user belongs to a host-control group;
#   * the pool's AXIOM_HOME, /var/lib/axiom/pools/NAME, mode 0700, owned by that user
#     (an existing directory owned by anyone else is refused, never taken over);
#   * /etc/axiom/runner.env and /etc/axiom/pools/NAME.env from the examples if missing
#     (root, mode 0600) and /etc/axiom/credentials (root, mode 0700);
#   * with --install-unit, /etc/systemd/system/axiom-runner@.service and a daemon reload.
# It installs no Python code (see docs/deployment/runner.md) and starts nothing.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
pool=""
install_unit=0
dry_run=0
privileged_groups="root docker lxd libvirt sudo wheel adm disk kvm shadow systemd-journal"

usage() {
  sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --pool) pool="${2:-}"; shift 2 ;;
    --install-unit) install_unit=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    -h|--help) usage 0 ;;
    *) echo "unknown argument: $1" >&2; usage 2 ;;
  esac
done

# Pool names: AXIOM_WORKER_POOL rules, short enough for a 32-character user name.
if ! printf '%s' "$pool" | grep -Eq '^[a-z0-9][a-z0-9_-]{0,20}$'; then
  echo "--pool must be 1-21 of a-z, 0-9, '_' or '-', starting with a letter or digit" >&2
  exit 2
fi
user="axiom-pool-$pool"
home="/var/lib/axiom/pools/$pool"

run() {
  if [ "$dry_run" = 1 ]; then
    printf '+ %s\n' "$*"
  else
    "$@"
  fi
}

if [ "$dry_run" = 0 ] && [ "$(id -u)" != 0 ]; then
  echo "run as root (or with --dry-run to see the commands)" >&2
  exit 1
fi
if [ ! -f /sys/fs/cgroup/cgroup.controllers ]; then
  echo "cgroup v2 is required (unified hierarchy at /sys/fs/cgroup)" >&2
  exit 1
fi

# 1. The pool's own user and group.
if ! getent group "$user" >/dev/null; then
  run groupadd --system "$user"
fi
if ! id "$user" >/dev/null 2>&1; then
  run useradd --system --gid "$user" --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin --comment "Axiom worker pool $pool" "$user"
fi
if id "$user" >/dev/null 2>&1; then
  for g in $(id -nG "$user"); do
    for bad in $privileged_groups; do
      if [ "$g" = "$bad" ]; then
        echo "$user is a member of '$g', which grants control of the host; remove it" >&2
        exit 1
      fi
    done
  done
fi

# 2. The pool's AXIOM_HOME: private to the pool's user.
run install -d -m 0755 -o root -g root /var/lib/axiom /var/lib/axiom/pools
if [ -e "$home" ] || [ -L "$home" ]; then
  if [ -L "$home" ] || [ ! -d "$home" ]; then
    echo "$home exists and is not a directory" >&2
    exit 1
  fi
  owner="$(stat -c %U "$home")"
  if [ "$owner" != "$user" ]; then
    echo "$home is owned by $owner, not $user: it may hold another pool's data" >&2
    exit 1
  fi
  run chmod 0700 "$home"
else
  run install -d -m 0700 -o "$user" -g "$user" "$home"
fi

# 3. Configuration (root only: systemd reads it before dropping privileges).
run install -d -m 0755 -o root -g root /etc/axiom /etc/axiom/pools
run install -d -m 0700 -o root -g root /etc/axiom/credentials
if [ ! -e /etc/axiom/runner.env ]; then
  run install -m 0600 -o root -g root "$here/runner.env.example" /etc/axiom/runner.env
fi
if [ ! -e "/etc/axiom/pools/$pool.env" ]; then
  run install -m 0600 -o root -g root "$here/pool.env.example" "/etc/axiom/pools/$pool.env"
fi

# 4. The unit template.
if [ "$install_unit" = 1 ]; then
  run install -m 0644 -o root -g root "$here/axiom-runner@.service" \
    /etc/systemd/system/axiom-runner@.service
  if command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
    run systemctl daemon-reload
  else
    echo "systemd is not running here; skipped daemon-reload" >&2
  fi
fi

cat <<EOF
Pool '$pool' provisioned: user $user, AXIOM_HOME $home.
Next: edit /etc/axiom/runner.env and /etc/axiom/pools/$pool.env, put credentials under
/etc/axiom/credentials (root, 0600), set IPAddressAllow= in a drop-in
(systemctl edit axiom-runner@$pool), then:
  systemctl enable --now axiom-runner@$pool
  journalctl -u axiom-runner@$pool
EOF

#!/usr/bin/env bash
# ADR-027: validate the monitoring examples with the official tools (run in CI and locally).
#   * promtool: the Prometheus configuration and rules, and the rule unit tests (each test
#     feeds synthetic series and checks that a failure condition fires, or does not);
#   * amtool: the Alertmanager configuration and where each kind of alert is routed.
# Needs Docker. Images are pinned by digest.
set -euo pipefail

PROMETHEUS="prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996"
ALERTMANAGER="prom/alertmanager:v0.28.1@sha256:27c475db5fb156cab31d5c18a4251ac7ed567746a2483ff264516437a39b15ba"
here="$(cd "$(dirname "$0")/.." && pwd)"
dir="$here/deploy/monitoring"
if command -v cygpath >/dev/null 2>&1; then dir="$(cygpath -m "$dir")"; fi
export MSYS_NO_PATHCONV=1

promtool() { docker run --rm -v "$dir:/m:ro" -w /m/prometheus/tests --entrypoint promtool "$PROMETHEUS" "$@"; }
amtool() { docker run --rm -v "$dir:/m:ro" --entrypoint amtool "$ALERTMANAGER" "$@"; }

promtool check config --syntax-only /m/prometheus/prometheus.yml
promtool check rules /m/prometheus/rules/axiom-rules.yml
promtool test rules axiom-rules.test.yml
amtool check-config /m/alertmanager/alertmanager.yml

route() {  # expected receiver, then labels
  local want="$1"; shift
  local got
  got="$(amtool config routes test --config.file=/m/alertmanager/alertmanager.yml "$@" | tr -d '\r')"
  if [ "$got" != "$want" ]; then
    echo "routing $*: expected $want, got $got" >&2
    exit 1
  fi
  echo "route ok: $* -> $got"
}
route platform-page alertname=AxiomDatabaseUnavailable severity=critical owner=platform
route security-page alertname=AxiomAuditChainBroken severity=critical owner=security
route security-chat alertname=AxiomSignInFailuresHigh severity=warning owner=security
route data-operations-chat alertname=AxiomBackupFailed severity=warning owner=data-operations
route platform-chat alertname=AxiomJobQueueDelayHigh severity=warning owner=platform
route blackhole alertname=AxiomApiRestarted severity=info owner=platform
echo "monitoring examples: all checks passed"

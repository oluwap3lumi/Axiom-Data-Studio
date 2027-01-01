#!/usr/bin/env bash
# ADR-027 end to end (Linux, Docker): a real Prometheus, configured from the shipped example
# and rules, scrapes a running Axiom API with the metrics token. Checks that:
#   * the authorised scrape succeeds and carries the dependency, process and job series;
#   * a scrape with a wrong token is refused (the target is down);
#   * the shipped rules load and evaluate against real data (a pending alert).
set -euo pipefail

PROMETHEUS="prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996"
root="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"
name="axiom-monitoring-e2e-$$"
api_pid=""
cleanup() {
  docker rm -f "$name" >/dev/null 2>&1 || echo "note: no Prometheus container to remove"
  if [ -n "$api_pid" ]; then kill "$api_pid" 2>/dev/null || echo "note: API already stopped"; fi
  rm -rf "$work"
}
trap cleanup EXIT

token="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
install -m 0644 /dev/null "$work/token"  # readable by the container's nobody user
printf '%s' "$token" > "$work/token"
printf '%s' "wrong-token-wrong-token-wrong-token" > "$work/wrong"

AXIOM_HOME="$work/home" AXIOM_METRICS_TOKEN="$token" AXIOM_LOG_FORMAT=json \
  uv run --locked axiom-api > "$work/api.log" 2>&1 &
api_pid=$!
for _ in $(seq 1 60); do
  curl -fsS http://127.0.0.1:8000/api/v1/live >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS http://127.0.0.1:8000/api/v1/live

# The shipped example, with test paths, a short interval and a wrong-token target added.
sed -e 's#/etc/prometheus/secrets/axiom-metrics-token#/cfg/token#' \
    -e 's#/etc/prometheus/rules/axiom-rules.yml#/rules/axiom-rules.yml#' \
    -e 's#scrape_interval: 30s#scrape_interval: 5s#' \
    -e 's#evaluation_interval: 30s#evaluation_interval: 5s#' \
    -e 's#scrape_timeout: 20s#scrape_timeout: 5s#' \
    "$root/deploy/monitoring/prometheus/prometheus.yml" > "$work/prometheus.yml"
cat >> "$work/prometheus.yml" <<'YAML'
  - job_name: axiom-api-wrong-token
    metrics_path: /api/v1/metrics
    authorization:
      type: Bearer
      credentials_file: /cfg/wrong
    static_configs:
      - targets: ["127.0.0.1:8000"]
YAML
cp "$root/deploy/monitoring/prometheus/rules/axiom-rules.yml" "$work/axiom-rules.yml"
chmod a+r "$work"/*

docker run -d --name "$name" --network host \
  -v "$work/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
  -v "$work/token:/cfg/token:ro" -v "$work/wrong:/cfg/wrong:ro" \
  -v "$work/axiom-rules.yml:/rules/axiom-rules.yml:ro" \
  "$PROMETHEUS" --config.file=/etc/prometheus/prometheus.yml \
  --web.listen-address=127.0.0.1:9090 >/dev/null

uv run --locked python - <<'PY'
import json, time, urllib.parse, urllib.request

def query(q: str) -> list:
    url = "http://127.0.0.1:9090/api/v1/query?" + urllib.parse.urlencode({"query": q})
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r)["data"]["result"]

def value(q: str) -> float | None:
    res = query(q)
    return float(res[0]["value"][1]) if res else None

deadline = time.time() + 90
while time.time() < deadline:
    try:
        if value('up{job="axiom-api"}') == 1 and value('up{job="axiom-api-wrong-token"}') == 0:
            break
    except OSError:
        pass
    time.sleep(2)
else:
    raise SystemExit("Prometheus did not scrape the API as expected")

checks = {
    'up{job="axiom-api"}': 1,
    'up{job="axiom-api-wrong-token"}': 0,
    'axiom_dependency_up{job="axiom-api",dependency="database"}': 1,
    'axiom_metrics_database_ok{job="axiom-api"}': 1,
    'count(process_resident_memory_bytes{job="axiom-api"})': 1,
    'count(axiom_info{job="axiom-api",mode="local"})': 1,
    'count(axiom_http_requests_total{job="axiom-api"}) > 0': None,
}
for q, want in checks.items():
    got = value(q)
    ok = got is not None if want is None else got == want
    print(f"{'ok ' if ok else 'BAD'} {q} = {got}")
    if not ok:
        raise SystemExit(1)

with urllib.request.urlopen("http://127.0.0.1:9090/api/v1/rules", timeout=5) as r:
    groups = json.load(r)["data"]["groups"]
print("rule groups loaded:", len(groups))
assert len(groups) == 9, [g["name"] for g in groups]
deadline = time.time() + 60
while time.time() < deadline:
    with urllib.request.urlopen("http://127.0.0.1:9090/api/v1/alerts", timeout=5) as r:
        alerts = {a["labels"]["alertname"]: a["state"] for a in json.load(r)["data"]["alerts"]}
    if alerts.get("AxiomBackupNeverSucceeded") == "pending":
        break
    time.sleep(2)
print("alerts:", alerts)
# No backup was ever recorded in this fresh workspace: the rule is pending (for: 1h).
assert alerts.get("AxiomBackupNeverSucceeded") == "pending", alerts
assert "AxiomApiDown" not in alerts and "AxiomDatabaseUnavailable" not in alerts, alerts
print("monitoring end to end: ok")
PY
if grep -q "$token" "$work/api.log"; then
  echo "the metrics token appeared in the API log" >&2
  exit 1
fi

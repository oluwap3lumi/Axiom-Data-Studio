"""Writes deploy/monitoring/grafana/dashboards/axiom-overview.json (ADR-027).

Run ``uv run python scripts/build_grafana_dashboard.py`` after changing a panel; the test
suite checks that the committed file matches this script and that every metric it uses is
one Axiom exports (or a node_exporter / Prometheus series).

Layout: a row of stat tiles (headline state), then one row per component. One unit per
panel, never two y-axes; series colours follow Grafana's fixed classic palette, status
colours only in threshold tiles, which also carry a text value.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = (
    Path(__file__).resolve().parents[1] / "deploy/monitoring/grafana/dashboards/axiom-overview.json"
)
DS = {"type": "prometheus", "uid": "${datasource}"}
W = 24
_ids = iter(range(1, 1000))


def target(expr: str, legend: str = "", instant: bool = False) -> dict[str, Any]:
    t: dict[str, Any] = {"datasource": DS, "expr": expr, "refId": "A", "legendFormat": legend}
    if instant:
        t["instant"], t["range"] = True, False
    return t


def stat(
    title: str,
    expr: str,
    unit: str,
    x: int,
    y: int,
    steps: list[tuple[str, float | None]],
    description: str,
    mappings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": next(_ids),
        "type": "stat",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"h": 4, "w": 3, "x": x, "y": y},
        "targets": [target(expr, instant=True)],
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": "background",
            "graphMode": "none",
            "textMode": "value",
        },
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "noValue": "no data",
                "mappings": mappings or [],
                "thresholds": {
                    "mode": "absolute",
                    "steps": [{"color": c, "value": v} for c, v in steps],
                },
            },
            "overrides": [],
        },
    }


def series(
    title: str,
    targets: list[dict[str, Any]],
    unit: str,
    x: int,
    y: int,
    w: int,
    description: str,
    stack: bool = False,
) -> dict[str, Any]:
    for i, t in enumerate(targets):
        t["refId"] = chr(ord("A") + i)
    return {
        "id": next(_ids),
        "type": "timeseries",
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"h": 8, "w": w, "x": x, "y": y},
        "targets": targets,
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "min": 0,
                **({"max": 1} if unit == "percentunit" else {}),
                "color": {"mode": "palette-classic"},
                "custom": {
                    "lineWidth": 2,
                    "fillOpacity": 10 if stack else 0,
                    "showPoints": "never",
                    "stacking": {"mode": "normal" if stack else "none", "group": "A"},
                },
            },
            "overrides": [],
        },
    }


def row(title: str, y: int) -> dict[str, Any]:
    return {
        "id": next(_ids),
        "type": "row",
        "title": title,
        "collapsed": False,
        "gridPos": {"h": 1, "w": W, "x": 0, "y": y},
        "panels": [],
    }


GOOD, WARN, BAD, NEUTRAL = "green", "orange", "red", "text"
UPDOWN = [{"type": "value", "options": {"0": {"text": "DOWN"}, "1": {"text": "UP"}}}]
# -1 is never a measured value here: it stands for "no run recorded" and is always shown as
# text with its own colour, never as a number.
YESNO = [
    {
        "type": "value",
        "options": {
            "0": {"text": "FAILED", "color": BAD},
            "1": {"text": "OK", "color": GOOD},
            "-1": {"text": "not run", "color": WARN},
        },
    }
]
NEVER = [{"type": "value", "options": {"-1": {"text": "never", "color": BAD}}}]
INST = 'instance=~"$instance"'
J = 'job="axiom-api"'
# Only when this scrape read the database: otherwise the tile shows "no data", never a
# made-up "never" or 0.
DB_READ = f"and on () (max(axiom_metrics_database_ok{{{J}}}) == 1)"


def panels() -> list[dict[str, Any]]:
    p: list[dict[str, Any]] = [row("Overview", 0)]
    tiles = [
        (
            "API targets up",
            f"sum(up{{{J}}})",
            "none",
            [(NEUTRAL, None), (BAD, 0), (GOOD, 1)],
            "API processes Prometheus can scrape.",
            None,
        ),
        (
            "Database",
            f'min(axiom_dependency_up{{{J},dependency="database"}})',
            "none",
            [(NEUTRAL, None), (BAD, 0), (GOOD, 1)],
            "Lowest database check across API hosts.",
            UPDOWN,
        ),
        (
            "5xx ratio (1h)",
            f'(sum(rate(axiom_http_requests_total{{{J},status=~"5.."}}[1h])) or vector(0)) / sum(rate(axiom_http_requests_total{{{J}}}[1h]))',
            "percentunit",
            [(NEUTRAL, None), (GOOD, 0), (WARN, 0.005), (BAD, 0.03)],
            "Share of API requests answered with a 5xx; objective under 0.5%. No data without requests.",
            None,
        ),
        (
            "p95 latency",
            "max(axiom:http_request_duration:p95_5m)",
            "s",
            [(NEUTRAL, None), (GOOD, 0), (WARN, 1.5), (BAD, 5)],
            "Interactive requests, 5-minute window; objective 1.5 s.",
            None,
        ),
        (
            "Runners up",
            f'(sum(max by (pool) (axiom_runners{{{J},status="up"}})) or vector(0)) {DB_READ}',
            "none",
            [(NEUTRAL, None), (BAD, 0), (GOOD, 1)],
            "Runners renewing their registration, all pools.",
            None,
        ),
        (
            "Oldest queued job",
            f"(max(axiom_job_queue_oldest_age_seconds{{{J}}}) or vector(0)) {DB_READ}",
            "s",
            [(NEUTRAL, None), (GOOD, 0), (WARN, 900), (BAD, 3600)],
            "Wait of the oldest queued job; 0 when nothing waits.",
            None,
        ),
        (
            "Last good backup",
            f'((time() - max(axiom_ops_last_run_timestamp_seconds{{{J},task="backup",outcome="ok"}})) or vector(-1)) {DB_READ}',
            "s",
            [(NEUTRAL, None), (GOOD, 0), (WARN, 86400), (BAD, 93600)],
            "Age of the latest successful backup; 'never' if none was recorded.",
            NEVER,
        ),
        (
            "Audit chain",
            f'(max(axiom_ops_last_run_success{{{J},task="audit_verify"}}) or vector(-1)) {DB_READ}',
            "none",
            [(NEUTRAL, None), (BAD, 0), (GOOD, 1)],
            "Result of the latest audit-verify run.",
            YESNO,
        ),
    ]
    for i, (t, e, u, s, d, m) in enumerate(tiles):
        p.append(stat(t, e, u, 3 * i, 1, s, d, m))
    y = 5
    p.append(row("API", y))
    y += 1
    p += [
        series(
            "Requests by status class",
            [
                target(
                    f'sum by (class) (label_replace(rate(axiom_http_requests_total{{{J},{INST}}}[5m]), "class", "${{1}}xx", "status", "(.).."))',
                    "{{class}}",
                )
            ],
            "reqps",
            0,
            y,
            8,
            "Requests per second, all API hosts.",
            stack=True,
        ),
        series(
            "p95 interactive latency",
            [target("axiom:http_request_duration:p95_5m", "p95")],
            "s",
            8,
            y,
            8,
            "Excludes uploads, downloads, exports, SQL runs and copilot messages.",
        ),
        series(
            "Authentication failures",
            [
                target(
                    f"sum by (kind) (rate(axiom_auth_failures_total{{{J},{INST}}}[5m]))", "{{kind}}"
                )
            ],
            "reqps",
            16,
            y,
            8,
            "Refused service tokens, sessions, permissions and sign-ins.",
        ),
    ]
    y += 8
    p.append(row("Database", y))
    y += 1
    p += [
        series(
            "Statement time p95",
            [target("axiom:db_query_duration:p95_5m", "{{instance}}")],
            "s",
            0,
            y,
            8,
            "Per API host.",
        ),
        series(
            "Connection pool use",
            [
                target(
                    f'max by (instance) (axiom_db_pool_connections{{{J},{INST},state="in_use"}}) / max by (instance) (axiom_db_pool_max_connections{{{J},{INST}}})',
                    "{{instance}}",
                )
            ],
            "percentunit",
            8,
            y,
            8,
            "In-use connections over pool size plus overflow.",
        ),
        series(
            "Database errors",
            [target(f"sum by (kind) (rate(axiom_db_errors_total{{{J},{INST}}}[5m]))", "{{kind}}")],
            "ops",
            16,
            y,
            8,
            "Unavailable, pool timeouts and other errors.",
        ),
    ]
    y += 8
    p.append(row("Jobs and runners", y))
    y += 1
    p += [
        series(
            "Queued jobs", [target("axiom:jobs_queued", "{{pool}}")], "none", 0, y, 6, "By pool."
        ),
        series(
            "Job start delay p95",
            [
                target(
                    f'max by (pool) (axiom_job_start_delay_seconds{{{J},quantile="0.95"}})',
                    "{{pool}}",
                )
            ],
            "s",
            6,
            y,
            6,
            "Jobs started in the last 15 minutes; objective 5 minutes.",
        ),
        series(
            "Job slots",
            [
                target(f"max by (pool) (axiom_runner_slots_busy{{{J}}})", "busy {{pool}}"),
                target(f"max by (pool) (axiom_runner_slots{{{J}}})", "total {{pool}}"),
            ],
            "none",
            12,
            y,
            6,
            "Busy and total slots of the runners that are up.",
        ),
        series(
            "Job failures (last 15 min)",
            [target("axiom:job_failures:last15m", "{{pool}} {{kind}}")],
            "none",
            18,
            y,
            6,
            "Failed jobs by pool and kind.",
        ),
    ]
    y += 8
    p += [
        series(
            "Runner starts (last hour)",
            [target(f"max by (pool) (axiom_runner_starts_last_hour{{{J}}})", "{{pool}}")],
            "none",
            0,
            y,
            8,
            "Restarts show here; a deployment restarts each runner once.",
        ),
        series(
            "Runner memory",
            [target(f"max by (runner) (axiom_runner_resident_memory_bytes{{{J}}})", "{{runner}}")],
            "bytes",
            8,
            y,
            8,
            "Runner processes, not their jobs.",
        ),
        series(
            "Lost runners",
            [target(f'max by (pool) (axiom_runners{{{J},status="lost"}})', "{{pool}}")],
            "none",
            16,
            y,
            8,
            "Stopped renewing without a clean stop, last hour.",
        ),
    ]
    y += 8
    p.append(row("Storage and resources", y))
    y += 1
    p += [
        series(
            "Object-store errors",
            [
                target(
                    f"sum by (operation) (rate(axiom_object_store_errors_total{{{J},{INST}}}[5m]))",
                    "api {{operation}}",
                ),
                target(
                    f"sum by (operation) (rate(axiom_runner_object_store_errors_total{{{J}}}[5m]))",
                    "runner {{operation}}",
                ),
            ],
            "ops",
            0,
            y,
            8,
            "Failed operations per second.",
        ),
        series(
            "API memory",
            [target(f"process_resident_memory_bytes{{{J},{INST}}}", "{{instance}}")],
            "bytes",
            8,
            y,
            8,
            "Resident memory per API process.",
        ),
        series(
            "API CPU",
            [target(f"rate(process_cpu_seconds_total{{{J},{INST}}}[5m])", "{{instance}}")],
            "percentunit",
            16,
            y,
            8,
            "Share of one core per API process.",
        ),
    ]
    return p


def dashboard() -> dict[str, Any]:
    return {
        "uid": "axiom-overview",
        "title": "Axiom Data Studio: operations",
        "description": "ADR-027. Alerts: deploy/monitoring/prometheus/rules/axiom-rules.yml.",
        "tags": ["axiom"],
        "timezone": "utc",
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        "refresh": "1m",
        "time": {"from": "now-6h", "to": "now"},
        "templating": {
            "list": [
                {
                    "name": "datasource",
                    "type": "datasource",
                    "query": "prometheus",
                    "label": "Data source",
                    "current": {},
                    "hide": 0,
                },
                {
                    "name": "instance",
                    "type": "query",
                    "label": "API host",
                    "datasource": DS,
                    "query": {"query": 'label_values(up{job="axiom-api"}, instance)', "refId": "I"},
                    "definition": 'label_values(up{job="axiom-api"}, instance)',
                    "includeAll": True,
                    "multi": True,
                    "allValue": ".*",
                    "current": {},
                    "refresh": 2,
                },
            ]
        },
        "annotations": {
            "list": [
                {
                    "name": "API restarts",
                    "datasource": DS,
                    "enable": True,
                    "iconColor": "blue",
                    "expr": 'changes(process_start_time_seconds{job="axiom-api"}[2m]) > 0',
                    "titleFormat": "API restarted",
                    "textFormat": "{{instance}}",
                },
            ]
        },
        "panels": panels(),
    }


def render() -> str:
    return json.dumps(dashboard(), indent=2) + "\n"


if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(), encoding="utf-8", newline="\n")
    print(OUT)

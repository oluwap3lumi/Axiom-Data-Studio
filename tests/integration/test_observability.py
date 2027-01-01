"""ADR-027 gate: health endpoints reflect dependencies; /metrics serves every series the
alert rules and dashboard use, survives a database outage and stays token-protected;
runners, backups and audit checks report through the database; trace ids join a request
to the job it queued."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update

from axiom_api import admin, admin_audit, fleet, observability
from axiom_api import jobs as jobq
from axiom_api.main import create_app
from axiom_api.persistence.db import session_scope, utcnow
from axiom_api.persistence.models import Job, OpsRun, RunnerInstance
from axiom_api.routes import ops
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.handlers import JobContext
from axiom_runner.worker import Runner
from tests.conftest import TOKEN

V1 = "/api/v1"
METRICS = "m" * 40
ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "deploy/monitoring/prometheus/rules/axiom-rules.yml"
DASHBOARD = ROOT / "deploy/monitoring/grafana/dashboards/axiom-overview.json"
# Series from other exporters that the rules and dashboard use.
EXTERNAL = {
    "up",
    "node_filesystem_avail_bytes",
    "node_filesystem_size_bytes",
    "node_cpu_seconds_total",
    "node_memory_MemAvailable_bytes",
    "node_memory_MemTotal_bytes",
}


@pytest.fixture
def mstate(settings: Settings) -> Any:
    state = AppState.build(replace(settings, metrics_token=METRICS))
    yield state
    state.engine.dispose()


@pytest.fixture
def mclient(mstate: AppState) -> Any:
    with TestClient(
        create_app(mstate.settings, mstate), headers={"Authorization": f"Bearer {TOKEN}"}
    ) as c:
        yield c


def _metrics(c: TestClient) -> str:
    r = c.get(f"{V1}/metrics", headers={"Authorization": f"Bearer {METRICS}"})
    assert r.status_code == 200, r.text
    return r.text


def _families(body: str) -> set[str]:
    return set(re.findall(r"^# TYPE (\S+) \w+$", body, re.M))


def _project(c: TestClient) -> str:
    r = c.post(f"{V1}/projects", json={"name": f"obs {time.monotonic_ns()}"})
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def _value(body: str, series: str) -> float | None:
    m = re.search(rf"^{re.escape(series)} (\S+)$", body, re.M)
    return float(m.group(1)) if m else None


# --- health ----------------------------------------------------------------------------------
def test_live_checks_nothing_but_the_process(mclient: TestClient, mstate: AppState) -> None:
    r = mclient.get(f"{V1}/live")
    assert r.status_code == 200 and r.json()["status"] == "alive"
    mstate.engine.dispose()
    broken = create_engine("sqlite:///" + str(Path(mstate.settings.home) / "no/such/dir/x.db"))
    original, mstate.engine = mstate.engine, broken
    try:
        assert mclient.get(f"{V1}/live").status_code == 200
        ready = mclient.get(f"{V1}/ready")
        assert ready.status_code == 503
        body = ready.json()
        assert body["checks"]["database"] is False and body["checks"]["schema"] is False
        assert body["dependencies"]["database"]["required"] is True
        assert "runners" not in body["dependencies"]  # not checked without a database
        # The metrics scrape still answers, and says the database is down.
        text = _metrics(mclient)
        assert 'axiom_dependency_up{dependency="database"} 0' in text
        assert _value(text, "axiom_metrics_database_ok") == 0
        assert "process_cpu_seconds_total" in text and "axiom_http_requests_total" in text
        assert "axiom_jobs{" not in text
    finally:
        mstate.engine = original


def test_ready_reports_latency_and_runner_availability(
    mclient: TestClient, mstate: AppState
) -> None:
    body = mclient.get(f"{V1}/ready").json()
    assert body["status"] == "ready"
    deps = body["dependencies"]
    assert {"database", "schema", "signing_key", "runners"} <= set(deps)
    assert all(d["latency_ms"] >= 0 for d in deps.values())
    assert deps["runners"]["required"] is False and "runners" not in body["checks"]
    # A queued job and no runner: reported, but the API stays ready (it serves reads).
    pid = _project(mclient)
    with session_scope(mstate.sessions) as s:
        jobq.enqueue(s, project_id=pid, kind="test.echo", payload={})
    body = mclient.get(f"{V1}/ready").json()
    assert body["status"] == "ready"
    assert body["dependencies"]["runners"]["ok"] is False
    assert body["dependencies"]["runners"]["detail"]["pools_waiting_without_runner"] == ["default"]
    runner = Runner(mstate)
    assert runner.register()
    body = mclient.get(f"{V1}/ready").json()
    assert body["dependencies"]["runners"]["ok"] is True
    assert body["dependencies"]["runners"]["detail"]["pools_up"] == ["default"]


def test_a_hanging_check_fails_within_the_timeout(
    mstate: AppState, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = replace_settings(mstate, ready_timeout_s=0.5)
    monkeypatch.setattr(ops, "_database", lambda _s: time.sleep(3))
    started = time.perf_counter()
    results = ops.run_checks(state, runners=False)
    assert time.perf_counter() - started < 2.5
    assert results["database"].ok is False and results["schema"].ok is False
    assert results["signing_key"].ok is True


def replace_settings(state: AppState, **changes: Any) -> AppState:
    state.settings = replace(state.settings, **changes)
    return state


# --- metrics ---------------------------------------------------------------------------------
def _referenced_metrics() -> set[str]:
    text = RULES.read_text(encoding="utf-8") + DASHBOARD.read_text(encoding="utf-8")
    exprs = re.findall(r"\b((?:axiom|process|node)_[A-Za-z0-9_]+|up)\b(?=\s*[{\[(\s)\"/]|$)", text)
    names = set()
    for found in exprs:
        name = found
        for suffix in ("_bucket", "_sum", "_count"):
            name = name.removesuffix(suffix)
        names.add(name)
    return names


def test_every_series_used_by_alerts_and_dashboard_is_exported(
    mclient: TestClient, mstate: AppState
) -> None:
    mclient.get(f"{V1}/projects")
    families = _families(_metrics(mclient))
    with mstate.sessions() as s:  # server mode only
        families |= _families("\n".join(fleet.session_lines(s)))
    used = _referenced_metrics() - EXTERNAL
    if not sys.platform.startswith("linux"):  # measured from /proc only (left out elsewhere)
        used -= {"process_resident_memory_bytes", "process_open_fds", "process_max_fds"}
    missing = sorted(used - families)
    assert not missing, f"used by rules or dashboard but not exported: {missing}"
    # And the rules only use external series we document.
    assert {"up", "node_cpu_seconds_total"} <= _referenced_metrics()


def test_dashboard_file_is_generated_from_the_script() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "build_grafana_dashboard", ROOT / "scripts/build_grafana_dashboard.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert DASHBOARD.read_text(encoding="utf-8") == module.render()
    board = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    ids = [p["id"] for p in board["panels"]]
    assert len(ids) == len(set(ids))
    for panel in board["panels"]:
        if panel["type"] != "row":
            assert panel["fieldConfig"]["defaults"]["unit"], panel["title"]
            assert panel["description"], panel["title"]


def test_metrics_stay_protected(mclient: TestClient, mstate: AppState) -> None:
    for headers in ({}, {"Authorization": f"Bearer {TOKEN}"}, {"Authorization": "Bearer nope"}):
        assert mclient.get(f"{V1}/metrics", headers=headers).status_code == 404
    body = _metrics(mclient)
    assert TOKEN not in body and METRICS not in body
    assert str(mstate.settings.home) not in body and "\\" not in body


def test_auth_failures_are_counted(mclient: TestClient, mstate: AppState) -> None:
    series = 'axiom_auth_failures_total{kind="service_token",reason="unauthorized"}'
    before = _value(_metrics(mclient), series) or 0
    anon = TestClient(create_app(mstate.settings, mstate))
    assert anon.get(f"{V1}/projects").status_code == 401
    assert _value(_metrics(mclient), series) == before + 1


def test_job_windows_and_retries(mclient: TestClient, mstate: AppState) -> None:
    pid = _project(mclient)
    now = utcnow()
    with session_scope(mstate.sessions) as s:
        failed = jobq.enqueue(s, project_id=pid, kind="test.echo", payload={})
        ok = jobq.enqueue(s, project_id=pid, kind="test.echo", payload={})
        s.flush()
        for job, state, code in ((failed, "failed", "boom"), (ok, "succeeded", None)):
            job.state, job.error_code = state, code
            job.started_at, job.finished_at = now - dt.timedelta(seconds=30), now
        retry = jobq.enqueue(s, project_id=pid, kind="test.echo", payload={}, retry_of_job=failed)
        assert retry.attempt == 2
    body = _metrics(mclient)
    assert (
        _value(
            body,
            'axiom_job_failures_last_15m{error_code="boom",kind="test.echo",pool="default"}',
        )
        == 1
    )
    assert (
        _value(
            body, 'axiom_jobs_finished_last_15m{kind="test.echo",pool="default",state="succeeded"}'
        )
        == 1
    )
    assert _value(body, 'axiom_job_duration_seconds{pool="default",quantile="0.5"}') == 30
    assert _value(body, 'axiom_job_retries_last_15m{pool="default"}') == 1
    assert (_value(body, 'axiom_job_queue_oldest_age_seconds{pool="default"}') or 0) >= 0


# --- runners ---------------------------------------------------------------------------------
def test_runner_registration_up_lost_stopped(mclient: TestClient, mstate: AppState) -> None:
    runner = Runner(mstate)
    assert runner.register()
    runner._busy = 1
    runner._finished = {"succeeded": 4, "failed": 1}
    runner.renew()
    body = _metrics(mclient)
    assert _value(body, 'axiom_runners{pool="default",status="up"}') == 1
    assert _value(body, 'axiom_runner_slots{pool="default"}') == max(
        1, mstate.settings.max_concurrent_jobs
    )
    assert _value(body, 'axiom_runner_slots_busy{pool="default"}') == 1
    assert _value(body, 'axiom_runner_starts_last_hour{pool="default"}') == 1
    label = f'pool="default",runner="{runner.owner}"'
    assert _value(body, f'axiom_runner_jobs_total{{{label},state="succeeded"}}') == 4
    assert (_value(body, f"axiom_runner_cpu_seconds_total{{{label}}}") or 0) > 0
    assert _value(body, f"axiom_runner_start_time_seconds{{{label}}}") == pytest.approx(
        runner.started_at.timestamp(), abs=0.01
    )

    # Stops renewing without a clean stop: lost, then (after an hour) only the restart shows.
    stale = utcnow() - fleet.lost_after(mstate.settings) - dt.timedelta(seconds=5)
    with session_scope(mstate.sessions) as s:
        s.execute(update(RunnerInstance).values(last_seen_at=stale))
    body = _metrics(mclient)
    assert _value(body, 'axiom_runners{pool="default",status="up"}') == 0
    assert _value(body, 'axiom_runners{pool="default",status="lost"}') == 1
    with session_scope(mstate.sessions) as s:
        s.execute(update(RunnerInstance).values(last_seen_at=utcnow() - dt.timedelta(hours=2)))
    assert _value(_metrics(mclient), 'axiom_runners{pool="default",status="lost"}') == 0

    # A clean stop is neither up nor lost.
    runner.renew()
    runner.unregister()
    body = _metrics(mclient)
    assert _value(body, 'axiom_runners{pool="default",status="up"}') == 0
    assert _value(body, 'axiom_runners{pool="default",status="lost"}') == 0
    # Rows older than a day are removed by runner maintenance.
    with session_scope(mstate.sessions) as s:
        s.execute(update(RunnerInstance).values(last_seen_at=utcnow() - dt.timedelta(days=2)))
        assert fleet.prune_runners(s) == 1


def test_forged_runner_stats_cannot_inject_series(mclient: TestClient, mstate: AppState) -> None:
    runner = Runner(mstate)
    runner.register()
    with session_scope(mstate.sessions) as s:
        row = s.get(RunnerInstance, runner.owner)
        assert row is not None
        row.stats = {
            "cpu_seconds": "1e309",
            "jobs": {'ok"} 1\naxiom_fake{a="': 5, "succeeded": 2},
            "object_store_errors": ["not", "a", "dict"],
        }
    body = _metrics(mclient)
    assert "axiom_fake" not in body
    assert (
        f'axiom_runner_jobs_total{{pool="default",runner="{runner.owner}",state="succeeded"}} 2'
        in body
    )
    assert f'axiom_runner_cpu_seconds_total{{pool="default",runner="{runner.owner}"}}' not in body


def test_trace_id_joins_request_job_and_job_logs(mclient: TestClient, mstate: AppState) -> None:
    trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    r = mclient.get(f"{V1}/projects", headers={"X-Request-ID": trace})
    assert r.headers["X-Trace-ID"] == trace and r.headers["X-Request-ID"] != trace
    bad = mclient.get(f"{V1}/projects", headers={"X-Request-ID": "not-a-trace\nid"})
    assert re.fullmatch(r"[0-9a-f]{32}", bad.headers["X-Trace-ID"])

    pid = _project(mclient)
    token = observability.trace_id.set(trace)
    try:
        with session_scope(mstate.sessions) as s:
            job_id = jobq.enqueue(s, project_id=pid, kind="test.trace", payload={}).id
    finally:
        observability.trace_id.reset(token)
    with mstate.sessions() as s:
        assert s.scalar(select(Job.trace_id).where(Job.id == job_id)) == trace

    seen: dict[str, Any] = {}

    def handler(_ctx: JobContext) -> dict[str, Any]:
        seen.update(trace=observability.trace_id.get(), project=observability.project_id.get())
        return {}

    runner = Runner(replace_settings(mstate, job_isolation="inline"), {"test.trace": handler})
    assert runner.run_once() == job_id
    assert seen == {"trace": trace, "project": pid}
    assert runner._finished == {"succeeded": 1} and runner._busy == 0


# --- maintenance results ----------------------------------------------------------------------
def test_backup_and_audit_results_are_exported(
    mclient: TestClient, mstate: AppState, tmp_path: Path
) -> None:
    settings = mstate.settings
    assert admin._backup(settings, tmp_path / "b1.zip") == 0
    body = _metrics(mclient)
    assert _value(body, 'axiom_ops_last_run_success{task="backup"}') == 1
    assert (_value(body, "axiom_backup_last_size_bytes") or 0) > 0
    ts = _value(body, 'axiom_ops_last_run_timestamp_seconds{outcome="ok",task="backup"}')
    assert ts is not None and abs(ts - time.time()) < 120

    (tmp_path / "a-file").write_bytes(b"x")  # the archive's directory is a file
    with pytest.raises(OSError):
        admin._backup(settings, tmp_path / "a-file" / "b2.zip")
    body = _metrics(mclient)
    assert _value(body, 'axiom_ops_last_run_success{task="backup"}') == 0
    assert _value(body, 'axiom_ops_last_run_timestamp_seconds{outcome="failed",task="backup"}')
    assert (_value(body, "axiom_backup_last_size_bytes") or 0) == 0

    verify_args = argparse.Namespace(
        public_key=[], external="auto", segments=False, archive=None, report=None
    )
    assert admin_audit.run(settings, "audit-verify", verify_args) == 0
    assert _value(_metrics(mclient), 'axiom_ops_last_run_success{task="audit_verify"}') == 1
    with mstate.sessions() as s:
        rows = s.scalars(select(OpsRun).order_by(OpsRun.finished_at)).all()
    assert [r.task for r in rows] == ["backup", "backup", "audit_verify"]
    assert rows[1].details == {"error": rows[1].details["error"]}
    assert all(str(tmp_path) not in json.dumps(r.details) for r in rows)


def test_recording_never_breaks_the_command(settings: Settings, tmp_path: Path) -> None:
    missing = replace(settings, home=tmp_path / "none", database_url=None)
    assert fleet.record_ops_run(missing, "backup", "ok", utcnow()) is False
    with pytest.raises(ValueError, match="unknown"):
        fleet.record_ops_run(settings, "rm -rf", "ok", utcnow())


DOC = ROOT / "docs/operations/observability.md"


def _alert_blocks() -> dict[str, str]:
    """Each alert rule's text (the rules file is plain YAML; PyYAML is not a dependency)."""
    parts = re.split(r"^\s*- (?:alert|record): ", RULES.read_text(encoding="utf-8"), flags=re.M)
    blocks = {}
    for part in parts[1:]:
        name, _, body = part.partition("\n")
        if "expr:" in body and "severity:" in body:
            blocks[name.strip()] = body
    return blocks


def test_every_alert_has_labels_and_a_documented_runbook() -> None:
    doc = DOC.read_text(encoding="utf-8")
    anchors = {
        re.sub(r"[^a-z0-9]", "", h.lower()) for h in re.findall(r"^#+ (.+)$", doc, flags=re.M)
    }
    blocks = _alert_blocks()
    assert len(blocks) > 20
    for name, body in blocks.items():
        for label in ("severity:", "owner:", "component:", "alertgroup:", "summary:", "runbook:"):
            assert label in body, (name, label)
        severity = re.search(r"severity: ([a-z]+)", body)
        assert severity is not None
        assert severity.group(1) in {"critical", "warning", "info"}, name
        runbook = re.search(r'runbook: "docs/operations/observability\.md#([a-z0-9]+)"', body)
        assert runbook is not None, name
        assert runbook.group(1) in anchors, (name, runbook.group(1))
        assert f"| {name} |" in doc, f"{name} missing from the alert table"

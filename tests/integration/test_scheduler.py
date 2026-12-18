"""P7.2 scheduling gate: explicit time zone and DST, persisted next trigger, no overlapping
runs, idempotent occurrences (across restarts and concurrent tickers), missed-run policy
(default skip and record), and report schedules — driven with explicit clock times."""

from __future__ import annotations

import datetime as dt
import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom_api.persistence.models import Job, Schedule, ScheduleOccurrence
from axiom_api.scheduler import tick
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, drain
from tests.integration.test_api_workflows import ORDER_TYPES, _import, _project

V1 = "/api/v1"
UTC = dt.UTC


def t(*a: int) -> dt.datetime:
    return dt.datetime(*a, tzinfo=UTC)


def _revision(client: TestClient, runner: Runner) -> tuple[str, str]:
    pid = _project(client, "Schedules")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "Nightly"}).json()
    doc = {
        "graph": {
            "nodes": [
                {
                    "id": "o",
                    "type": "dataset.source",
                    "version": 1,
                    "config": {"dataset_version_id": orders["latest_version"]["id"]},
                },
                {
                    "id": "f",
                    "type": "transform.filter",
                    "version": 1,
                    "config": {"predicates": [{"column": "status", "op": "eq", "value": "paid"}]},
                },
            ],
            "edges": [{"from_node": "o", "from_port": "table", "to_node": "f", "to_port": "table"}],
        }
    }
    rev = client.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": doc}).json()
    return pid, rev["id"]


def _schedule(
    client: TestClient,
    state: AppState,
    pid: str,
    target: str,
    *,
    start: dt.datetime,
    kind: str = "workflow_revision",
    **kw: Any,
) -> str:
    body = {
        "name": "Daily 09:00 London",
        "target_kind": kind,
        "target_id": target,
        "trigger": {"kind": "daily", "time": "09:00"},
        "timezone": "Europe/London",
        **kw,
    }
    r = client.post(f"{V1}/projects/{pid}/schedules", json=body)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    with state.sessions() as s:  # pretend it was created at `start` (deterministic clock)
        sched = s.get(Schedule, sid)
        assert sched is not None
        sched.checked_until, sched.next_run_at = start, start
        s.commit()
    return sid


def _occ(state: AppState, sid: str) -> list[tuple[str, str]]:
    with state.sessions() as s:
        rows = (
            s.query(ScheduleOccurrence)
            .filter_by(schedule_id=sid)
            .order_by(ScheduleOccurrence.scheduled_for)
            .all()
        )
        return [(r.occurrence_key, r.status) for r in rows]


def _jobs(state: AppState, kind: str = "workflow.run") -> int:
    with state.sessions() as s:
        return s.query(Job).filter_by(kind=kind).count()


def test_schedule_lifecycle_dst_overlap_missed_and_idempotency(
    client: TestClient, runner: Runner, state: AppState, settings: Settings
) -> None:
    pid, rev = _revision(client, runner)
    sid = _schedule(client, state, pid, rev, start=t(2026, 3, 27))
    base_jobs = _jobs(state)

    r = tick(state.sessions, t(2026, 3, 27, 9, 2))
    assert r.started == ["2026-03-27T09:00"] and _jobs(state) == base_jobs + 1
    with state.sessions() as s:
        sched = s.get(Schedule, sid)
        assert sched is not None and sched.next_run_at == t(2026, 3, 28, 9)  # persisted

    # Same tick again: nothing new. Rewinding the checkpoint re-finds the occurrence, but the
    # unique (schedule, local time) key stops a second start.
    assert tick(state.sessions, t(2026, 3, 27, 9, 2)).started == []
    with state.sessions() as s:
        sched = s.get(Schedule, sid)
        sched.checked_until, sched.next_run_at = t(2026, 3, 27), t(2026, 3, 27)  # type: ignore[union-attr]
        s.commit()
    again = tick(state.sessions, t(2026, 3, 27, 9, 2))
    assert again.started == [] and again.duplicates == 1 and _jobs(state) == base_jobs + 1

    # The 27 March run has not finished (not drained): the next occurrence is skipped.
    over = tick(state.sessions, t(2026, 3, 28, 9, 1))
    assert over.skipped_overlap == ["2026-03-28T09:00"] and _jobs(state) == base_jobs + 1
    drain(runner)

    # Clocks go forward on 29 March: 09:00 BST is 08:00 UTC.
    assert tick(state.sessions, t(2026, 3, 29, 7, 59)).started == []
    assert tick(state.sessions, t(2026, 3, 29, 8, 1)).started == ["2026-03-29T09:00"]
    drain(runner)

    # Runner stopped for three days; it is back two minutes after the 2 April slot.
    back = tick(state.sessions, t(2026, 4, 2, 8, 2))
    assert back.skipped_missed == ["2026-03-30T09:00", "2026-03-31T09:00", "2026-04-01T09:00"]
    assert back.started == ["2026-04-02T09:00"]
    drain(runner)

    # Restart: a new AppState on the same workspace keeps next_run_at and the history.
    restarted = AppState.build(settings)
    assert tick(restarted.sessions, t(2026, 4, 2, 8, 2)).started == []
    assert tick(restarted.sessions, t(2026, 4, 3, 8, 1)).started == ["2026-04-03T09:00"]
    statuses = dict(_occ(state, sid))
    assert statuses == {
        "2026-03-27T09:00": "started",
        "2026-03-28T09:00": "skipped_overlap",
        "2026-03-29T09:00": "started",
        "2026-03-30T09:00": "skipped_missed",
        "2026-03-31T09:00": "skipped_missed",
        "2026-04-01T09:00": "skipped_missed",
        "2026-04-02T09:00": "started",
        "2026-04-03T09:00": "started",
    }
    api = client.get(f"{V1}/projects/{pid}/schedules").json()[0]
    assert "only while the Axiom runner is running" in api["note"]
    assert api["next_run_local"] == "2026-04-04 09:00 BST" and len(api["occurrences"]) == 8


def test_concurrent_tickers_start_each_occurrence_once(
    client: TestClient, runner: Runner, state: AppState, settings: Settings
) -> None:
    pid, rev = _revision(client, runner)
    _schedule(client, state, pid, rev, start=t(2026, 6, 1))
    base = _jobs(state)
    states = [AppState.build(settings) for _ in range(4)]
    barrier = threading.Barrier(4)
    results = []

    def go(st: AppState) -> None:
        barrier.wait()
        results.append(tick(st.sessions, t(2026, 6, 1, 8, 1)))  # 09:00 BST

    threads = [threading.Thread(target=go, args=(st,)) for st in states]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    assert sum(len(r.started) for r in results) == 1 and _jobs(state) == base + 1


def test_run_latest_policy_and_report_target(
    client: TestClient, runner: Runner, state: AppState
) -> None:
    pid, rev = _revision(client, runner)
    sid = _schedule(client, state, pid, rev, start=t(2026, 7, 1), missed_policy="run_latest")
    r = tick(state.sessions, t(2026, 7, 4, 12))  # every slot missed; nothing on time
    assert r.skipped_missed == ["2026-07-01T09:00", "2026-07-02T09:00", "2026-07-03T09:00"]
    assert r.started == ["2026-07-04T09:00"]  # the most recent missed slot, once
    assert dict(_occ(state, sid))["2026-07-04T09:00"] == "started"

    rep = client.post(
        f"{V1}/projects/{pid}/reports",
        json={
            "definition": {
                "title": "Weekly note",
                "sections": [{"kind": "text", "body": "Status update."}],
            }
        },
    ).json()
    rsid = _schedule(client, state, pid, rep["id"], start=t(2026, 7, 6), kind="report")
    assert tick(state.sessions, t(2026, 7, 6, 8, 1)).started == ["2026-07-06T09:00"]
    drain(runner)
    assert len(client.get(f"{V1}/reports/{rep['id']}").json()["renders"]) == 1
    assert dict(_occ(state, rsid)) == {"2026-07-06T09:00": "started"}


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"timezone": "Mars/Olympus"}, "invalid_timezone"),
        ({"target_id": "00000000-0000-4000-8000-000000000000"}, "target_missing"),
    ],
)
def test_schedule_refusals(
    client: TestClient, runner: Runner, body: dict[str, Any], code: str
) -> None:
    pid, rev = _revision(client, runner)
    base = {
        "name": "x",
        "target_kind": "workflow_revision",
        "target_id": rev,
        "trigger": {"kind": "daily", "time": "09:00"},
        "timezone": "UTC",
    }
    r = client.post(f"{V1}/projects/{pid}/schedules", json={**base, **body})
    assert r.status_code == 422 and r.json()["code"] == code


def test_preview_and_pause(client: TestClient, runner: Runner) -> None:
    prev = client.post(
        f"{V1}/schedule-previews",
        json={
            "trigger": {"kind": "weekly", "time": "18:30", "weekdays": [0, 4]},
            "timezone": "America/New_York",
            "count": 4,
        },
    ).json()
    assert len(prev) == 4 and all(p["local"].split()[0] in {"Mon", "Fri"} for p in prev)
    assert "America/New_York" in client.get(f"{V1}/timezones").json()
    pid, rev = _revision(client, runner)
    s = client.post(
        f"{V1}/projects/{pid}/schedules",
        json={
            "name": "p",
            "target_kind": "workflow_revision",
            "target_id": rev,
            "trigger": {"kind": "hourly", "minute": 5},
            "timezone": "UTC",
        },
    ).json()
    paused = client.post(f"{V1}/schedules/{s['id']}/enabled", json={"enabled": False}).json()
    assert paused["enabled"] is False
    assert (
        client.post(f"{V1}/schedules/{s['id']}/enabled", json={"enabled": True}).json()["enabled"]
        is True
    )

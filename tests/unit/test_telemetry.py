"""ADR-027: trace ids, log redaction, process and database metrics, object-store counting."""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from axiom_api import fleet, telemetry
from axiom_api import observability as obs
from axiom_api.persistence.db import make_engine

HEX32 = re.compile(r"^[0-9a-f]{32}$")


def _record(msg: str, **kw: object) -> logging.LogRecord:
    rec = logging.LogRecord("axiom.test", logging.INFO, __file__, 1, msg, (), None)
    for k, v in kw.items():
        setattr(rec, k, v)
    return rec


def test_trace_id_comes_from_the_proxy_or_traceparent_or_is_new() -> None:
    nginx = "0af7651916cd43dd8448eb211c80319c"
    assert obs.incoming_trace_id(nginx, None) == nginx
    # A UUID with dashes (some proxies) is accepted as the same 32 digits.
    assert obs.incoming_trace_id("0AF76519-16CD-43DD-8448-EB211C80319C", None) == nginx
    parent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert obs.incoming_trace_id(None, parent) == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert obs.incoming_trace_id(nginx, parent) == nginx  # the proxy's id wins
    for bad in ("", "0" * 32, 'x"}\n{"level":"error', "a" * 31, "g" * 32, "a" * 200):
        fresh = obs.incoming_trace_id(bad, bad)
        assert HEX32.match(fresh) and fresh not in (bad, "0" * 32)
    assert obs.incoming_trace_id(None, "00-" + "0" * 32 + "-00f067aa0ba902b7-01") != "0" * 32
    assert obs.valid_trace_id(nginx) == nginx and obs.valid_trace_id("nope") is None


def test_json_line_carries_trace_and_project_ids() -> None:
    fmt = obs.JsonFormatter("runner")
    with obs.job_context("job-1", "run-1", "a" * 32, "proj-1"):
        line = json.loads(fmt.format(_record("finished")))
    assert line["trace_id"] == "a" * 32 and line["project_id"] == "proj-1"
    assert line["job_id"] == "job-1"
    outside = json.loads(fmt.format(_record("x")))
    assert "trace_id" not in outside and "project_id" not in outside


@pytest.mark.parametrize(
    "key", ["password", "db_password", "api_key", "token", "session_token", "cookie", "secret"]
)
def test_sensitive_field_names_are_masked(key: str) -> None:
    rec = _record("x", fields={key: "hunter2-value", "status": 200})
    for fmt in (obs.JsonFormatter("api"), obs.TextFormatter()):
        out = fmt.format(rec)
        assert "hunter2-value" not in out and obs.REDACTED in out and "200" in out


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        (
            "GET https://b.s3.amazonaws.com/k?X-Amz-Credential=AKIAEXAMPLE%2F2026&"
            "X-Amz-Signature=deadbeefcafe0123&X-Amz-Expires=60",
            "deadbeefcafe0123",
        ),
        ("https://acct.blob.core.windows.net/c/b?sv=2022&sig=abcDEF123%3D&se=1", "abcDEF123%3D"),
        ("header Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9"),
        ("connect postgresql://axiom_app:s3cr3t-pass@db.internal:5432/axiom", "s3cr3t-pass"),
        ("/api/axiom/auth/callback?code=oauth-code-123&state=xyz", "oauth-code-123"),
    ],
)
def test_secret_shaped_text_is_masked_anywhere(raw: str, secret: str) -> None:
    fmt = obs.RedactingFormatter(obs.JsonFormatter("api"), [])
    out = fmt.format(_record(raw))
    assert secret not in out and obs.REDACTED in out
    assert json.loads(out)["message"]  # still one JSON object


def test_redaction_keeps_ordinary_text() -> None:
    plain = "finished job=1 state=failed error_code=disk_limit_exceeded route=/api/v1/jobs"
    assert obs.redact_text(plain) == plain


def test_process_series_use_the_standard_names() -> None:
    text_out = "\n".join(obs.process_lines())
    assert "# TYPE process_cpu_seconds_total counter" in text_out
    assert re.search(r"^process_start_time_seconds \d+(\.\d+)?$", text_out, re.M)
    if sys.platform.startswith("linux"):
        assert re.search(r"^process_resident_memory_bytes \d+$", text_out, re.M)
        assert "process_open_fds" in text_out and "process_threads" in text_out
    else:  # not measured: left out, never reported as 0
        assert "process_resident_memory_bytes" not in text_out


def test_gauge_renders_labels() -> None:
    g = obs.Gauge("axiom_test_slots", "Test.")
    g.set(3, pool="a")
    g.add(1, pool="a")
    assert g.render()[-1] == 'axiom_test_slots{pool="a"} 4'


def _count(hist: obs.Histogram, **labels: str) -> int:
    with hist._lock:
        data = hist._data.get(tuple(sorted(labels.items())))
    return data[2] if data else 0


def test_statements_are_timed_and_errors_counted(tmp_path: Path, caplog: Any) -> None:
    engine = make_engine(tmp_path / "m.sqlite3")
    telemetry.instrument_engine(engine, slow_ms=1)
    before = _count(telemetry.DB_QUERY_SECONDS, statement="select")
    errors = telemetry.counter_values(telemetry.DB_ERRORS).get("other", 0)
    slow_sql = (
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 300000) "
        "SELECT count(*) FROM n WHERE i > 'secret-literal'"
    )
    try:
        with caplog.at_level(logging.WARNING, logger="axiom.db"), engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            conn.execute(text(slow_sql))
            conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"))
            conn.execute(text("INSERT INTO t VALUES (1)"))
            with pytest.raises(Exception, match="UNIQUE"):
                conn.execute(text("INSERT INTO t VALUES (1)"))
    finally:
        engine.dispose()
    assert _count(telemetry.DB_QUERY_SECONDS, statement="with") >= 1
    assert _count(telemetry.DB_QUERY_SECONDS, statement="select") >= before + 1
    assert telemetry.counter_values(telemetry.DB_ERRORS).get("other") == errors + 1
    slow = [r for r in caplog.records if r.getMessage() == "slow database statement"]
    assert slow and slow[0].fields["statement"] == "with"  # type: ignore[attr-defined]
    assert all("secret-literal" not in obs.JsonFormatter("api").format(r) for r in slow)
    pool = "\n".join(telemetry.pool_lines(engine))
    assert 'axiom_db_pool_connections{state="in_use"} 0' in pool
    assert "axiom_db_pool_max_connections" in pool


def test_statement_type_vocabulary_is_fixed() -> None:
    assert telemetry.statement_type("  select 1") == "select"
    assert telemetry.statement_type("PRAGMA x") == "other"
    assert telemetry.statement_type("") == "other"


class _FakeS3:
    def head_object(self, **_kw: Any) -> dict[str, Any]:
        return {"ContentLength": 1}

    def get_object(self, **_kw: Any) -> None:
        raise _ClientError("NoSuchKey")

    def put_object(self, **_kw: Any) -> None:
        raise _ClientError("AccessDenied")


class _ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def test_object_store_calls_are_counted_by_operation_and_outcome() -> None:
    client = telemetry.InstrumentedClient(_FakeS3())
    before = telemetry.counter_values(telemetry.OBJECT_STORE_REQUESTS)
    client.head_object(Bucket="b", Key="secret/key")
    for name in ("get_object", "put_object"):
        with pytest.raises(_ClientError):
            getattr(client, name)(Bucket="b", Key="k")
    after = telemetry.counter_values(telemetry.OBJECT_STORE_REQUESTS)
    for key in ("head_object|ok", "get_object|missing", "put_object|error"):
        assert after[key] == before.get(key, 0) + 1
    rendered = "\n".join(telemetry.OBJECT_STORE_REQUESTS.render())
    assert "secret/key" not in rendered


def test_unknown_auth_reasons_are_folded() -> None:
    before = telemetry.counter_values(telemetry.AUTH_FAILURES)
    telemetry.auth_failure("sign_in", "attacker-chosen\nvalue")
    telemetry.auth_failure("sign_in", "expired")
    after = telemetry.counter_values(telemetry.AUTH_FAILURES)
    # Label order is sorted by name: kind, then reason.
    assert after["sign_in|other"] == before.get("sign_in|other", 0) + 1
    assert after["sign_in|expired"] == before.get("sign_in|expired", 0) + 1


def test_runner_counters_from_the_database_are_checked() -> None:
    dirty = {
        "succeeded": 3,
        "failed": 1.0,
        'x"}\nfake_metric{a="1': 9,
        "UPPER": 2,
        "negative": -1,
        "nan": float("nan"),
        "flag": True,
        "text": "5",
    }
    assert fleet._clean_counts(dirty) == {"succeeded": 3.0, "failed": 1.0}
    assert fleet._clean_counts("not a dict") == {}

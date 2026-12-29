"""P8.5: JSON log lines carry ids and never exception messages; Prometheus text rendering."""

from __future__ import annotations

import json
import logging
import sys

from axiom_api import observability as obs


def _record(msg: str, **kw: object) -> logging.LogRecord:
    rec = logging.LogRecord("axiom.test", logging.WARNING, __file__, 1, msg, (), None)
    for k, v in kw.items():
        setattr(rec, k, v)
    return rec


def test_json_line_has_ids_and_fields() -> None:
    fmt = obs.JsonFormatter("api")
    token = obs.request_id.set("req-1")
    try:
        with obs.job_context("job-1", "run-1"):
            line = json.loads(fmt.format(_record("hello", fields={"status": 200})))
    finally:
        obs.request_id.reset(token)
    assert line["service"] == "api" and line["level"] == "warning" and line["message"] == "hello"
    assert (line["request_id"], line["job_id"], line["run_id"]) == ("req-1", "job-1", "run-1")
    assert line["status"] == 200 and line["ts"].endswith("+00:00")
    # Outside the context the ids are gone.
    assert "job_id" not in json.loads(fmt.format(_record("x")))


def test_exception_message_is_not_logged() -> None:
    secret = "row value 4111-1111-1111-1111"
    try:
        raise ValueError(secret)
    except ValueError:
        info = sys.exc_info()
    rec = _record("failed")
    rec.exc_info = info
    text = obs.JsonFormatter("runner").format(rec)
    assert secret not in text
    line = json.loads(text)
    assert line["exc_type"] == "ValueError"
    assert any("test_observability.py" in frame for frame in line["stack"])


def test_counter_and_histogram_render() -> None:
    c = obs.Counter("axiom_test_total", "Test counter.")
    c.inc(route='/a"b\\c\n')
    c.inc(2, route='/a"b\\c\n')
    lines = c.render()
    assert lines[0] == "# HELP axiom_test_total Test counter."
    assert lines[1] == "# TYPE axiom_test_total counter"
    assert lines[2] == 'axiom_test_total{route="/a\\"b\\\\c\\n"} 3'

    h = obs.Histogram("axiom_test_seconds", "Test.", buckets=(0.1, 1.0))
    for v in (0.05, 0.5, 5.0):
        h.observe(v, route="/x")
    body = "\n".join(h.render())
    assert 'axiom_test_seconds_bucket{route="/x",le="0.1"} 1' in body
    assert 'axiom_test_seconds_bucket{route="/x",le="1"} 2' in body
    assert 'axiom_test_seconds_bucket{route="/x",le="+Inf"} 3' in body
    assert 'axiom_test_seconds_count{route="/x"} 3' in body
    assert 'axiom_test_seconds_sum{route="/x"} 5.55' in body


def test_http_metrics_use_route_templates() -> None:
    m = obs.HttpMetrics()
    m.record("GET", "/api/v1/projects/{project_id}", 200, 0.01)
    body = "\n".join(m.render())
    assert 'route="/api/v1/projects/{project_id}"' in body and 'status="200"' in body


def test_text_lines_show_fields() -> None:
    line = obs.TextFormatter().format(_record("request", fields={"status": 200, "route": "/x"}))
    assert line.endswith("request status=200 route=/x")

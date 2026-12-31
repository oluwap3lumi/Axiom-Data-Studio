"""Logs and metrics for operators (P8.5). See ADR-017.

* **Logs**: ``AXIOM_LOG_FORMAT=json`` (the default in server mode) writes one JSON object per
  line with the time (UTC), level, logger, message and the request, job and run ids of the
  current context. Exceptions are logged as their type and stack frames (file, line,
  function) only: exception messages can quote data values (a failed type conversion, a
  database error), so they are left out of JSON logs. ``text`` keeps the earlier format for
  local debugging.
* **Metrics**: an in-process registry rendered in the Prometheus text format (version 0.0.4)
  at ``/api/v1/metrics`` when ``AXIOM_METRICS_TOKEN`` is set. Labels hold route templates,
  methods, status codes, job kinds, states and pools: never ids, paths with values, user
  names or data.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import logging
import math
import sys
import threading
import traceback
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from axiom_api.settings import Settings

request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
job_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("job_id", default=None)
run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("run_id", default=None)


@contextmanager
def job_context(job: str, run: str) -> Iterator[None]:
    """Tag every log line written while a job runs with its job and run ids."""
    t1, t2 = job_id.set(job), run_id.set(run)
    try:
        yield
    finally:
        job_id.reset(t1)
        run_id.reset(t2)


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": dt.datetime.fromtimestamp(record.created, dt.UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname.lower(),
            "service": self.service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, var in (("request_id", request_id), ("job_id", job_id), ("run_id", run_id)):
            value = var.get()
            if value:
                out[key] = value
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):  # never overwrite the fixed keys
            out.update({k: v for k, v in fields.items() if k not in out})
        if record.exc_info and record.exc_info[0] is not None:
            exc_type, _exc, tb = record.exc_info
            out["exc_type"] = exc_type.__name__
            out["stack"] = [
                f"{f.filename.replace(chr(92), '/').rsplit('/', 1)[-1]}:{f.lineno}:{f.name}"
                for f in traceback.extract_tb(tb)
            ][-20:]
        return json.dumps(out, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """Local mode: one readable line, with the structured fields appended as key=value."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict) and fields:
            line += " " + " ".join(f"{k}={v}" for k, v in fields.items())
        return line


REDACTED = "[redacted]"


def secret_values(settings: Settings) -> list[str]:
    """Every configured secret value, for log redaction (ADR-025). Longest first, so a URL
    is masked whole before its password part."""
    from urllib.parse import unquote, urlsplit  # noqa: PLC0415

    values = [
        settings.service_token,
        settings.oidc_client_secret,
        settings.s3_secret_access_key,
        settings.secrets_key,
        *settings.secrets_previous_keys,
        settings.metrics_token,
        settings.signing_key,
        _anthropic_key(),
    ]
    for url in (settings.database_url, settings.database_migration_url):
        if url:
            values.append(url)
            password = urlsplit(url).password
            if password:
                values += [password, unquote(password)]
    return sorted({v for v in values if v and len(v) >= 8}, key=len, reverse=True)


def _anthropic_key() -> str | None:
    from axiom_api.secret_sources import read_secret  # noqa: PLC0415

    try:
        return read_secret("ANTHROPIC_API_KEY")
    except ValueError:
        return None  # reported where the copilot uses it


class RedactingFormatter(logging.Formatter):
    """Masks known secret values anywhere in a formatted line, exception text included.

    Defence in depth: Axiom does not log secrets on purpose (settings have ``repr=False``,
    database errors hide parameters, S3 errors carry codes only). This catches what a
    library or a future change might write by mistake."""

    def __init__(self, inner: logging.Formatter, values: list[str]) -> None:
        super().__init__()
        self.inner, self.values = inner, values

    def format(self, record: logging.LogRecord) -> str:
        line = self.inner.format(record)
        for value in self.values:
            if value in line:
                line = line.replace(value, REDACTED)
        return line


def configure_logging(settings: Settings, service: str) -> None:
    """Root logging for the API or runner process (replaces earlier handlers)."""
    handler = logging.StreamHandler(sys.stderr)
    inner: logging.Formatter = JsonFormatter(service) if settings.log_json else TextFormatter()
    handler.setFormatter(RedactingFormatter(inner, secret_values(settings)))
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(settings.log_level)
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    # Raw request lines can carry query strings; Axiom writes its own request log instead.
    logging.getLogger("uvicorn.access").disabled = True


# --- metrics --------------------------------------------------------------------------------
Labels = tuple[tuple[str, str], ...]
DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)


def _labels(labels: dict[str, str]) -> Labels:
    return tuple(sorted(labels.items()))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt_labels(labels: Iterable[tuple[str, str]]) -> str:
    items = list(labels)
    if not items:
        return ""
    return "{" + ",".join(f'{k}="{_escape(v)}"' for k, v in items) + "}"


def _num(value: float) -> str:
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


class Counter:
    def __init__(self, name: str, help_text: str) -> None:
        self.name, self.help = name, help_text
        self._values: dict[Labels, float] = {}
        self._lock = threading.Lock()

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = _labels(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} counter"]
        lines += [f"{self.name}{_fmt_labels(k)} {_num(v)}" for k, v in items]
        return lines


class Histogram:
    def __init__(
        self, name: str, help_text: str, buckets: tuple[float, ...] = DEFAULT_BUCKETS
    ) -> None:
        self.name, self.help, self.buckets = name, help_text, buckets
        self._data: dict[Labels, tuple[list[int], float, int]] = {}
        self._lock = threading.Lock()

    def observe(self, value: float, **labels: str) -> None:
        key = _labels(labels)
        with self._lock:
            counts, total, n = self._data.get(key, ([0] * len(self.buckets), 0.0, 0))
            counts = list(counts)
            for i, bound in enumerate(self.buckets):
                if value <= bound:
                    counts[i] += 1
            self._data[key] = (counts, total + value, n + 1)

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._data.items())
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} histogram"]
        for key, (counts, total, n) in items:
            for bound, c in zip(self.buckets, counts, strict=True):
                lines.append(f"{self.name}_bucket{_fmt_labels([*key, ('le', _num(bound))])} {c}")
            lines.append(f"{self.name}_bucket{_fmt_labels([*key, ('le', '+Inf')])} {n}")
            lines.append(f"{self.name}_sum{_fmt_labels(key)} {_num(total)}")
            lines.append(f"{self.name}_count{_fmt_labels(key)} {n}")
        return lines


def gauge(name: str, help_text: str, samples: Iterable[tuple[dict[str, str], float]]) -> list[str]:
    lines = [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
    lines += [f"{name}{_fmt_labels(_labels(lbl))} {_num(v)}" for lbl, v in samples]
    return lines


AUDIT_FAILURES = Counter(
    "axiom_audit_write_failures_total",
    "Audit events that could not be written after the change committed (see the logs).",
)


class HttpMetrics:
    """Per-process request metrics (each API process has its own; scrape every process)."""

    def __init__(self) -> None:
        self.requests = Counter(
            "axiom_http_requests_total", "HTTP requests by method, route template and status."
        )
        self.duration = Histogram(
            "axiom_http_request_duration_seconds",
            "Time to answer HTTP requests, by method and route template.",
        )

    def record(self, method: str, route: str, status: int, seconds: float) -> None:
        self.requests.inc(method=method, route=route, status=str(status))
        self.duration.observe(seconds, method=method, route=route)

    def render(self) -> list[str]:
        return [*self.requests.render(), *self.duration.render()]

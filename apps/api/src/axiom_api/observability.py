"""Logs and metrics for operators (P8.5). See ADR-017.

* **Logs**: ``AXIOM_LOG_FORMAT=json`` (the default in server mode) writes one JSON object per
  line with the time (UTC), level, logger, message and the request, trace, project, job and
  run ids of the current context (ADR-027). Field values whose key names a secret, and
  secret-shaped text anywhere in a line (signed-URL parameters, bearer tokens, passwords in
  URLs), are masked. Exceptions are logged as their type and stack frames (file, line,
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
import importlib
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from axiom_api.settings import Settings

request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
job_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("job_id", default=None)
run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("run_id", default=None)
# ADR-027: the id that ties a request to the proxy's log line and to the jobs it queued, and
# the project a request or job works on (an id only, never a name).
trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)
project_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("project_id", default=None)
CONTEXT_VARS = (
    ("request_id", request_id),
    ("trace_id", trace_id),
    ("project_id", project_id),
    ("job_id", job_id),
    ("run_id", run_id),
)
PROCESS_START = time.time()  # process_start_time_seconds: restarts show as a new value

_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_NO_TRACE = "0" * 32


def incoming_trace_id(request_id_header: str | None, traceparent: str | None) -> str:
    """The trace id of a request: the proxy's ``X-Request-ID`` (nginx ``$request_id``, 32 hex
    digits, optionally with dashes), else the W3C ``traceparent`` trace id, else a new one.
    Anything else is ignored, so a caller cannot put arbitrary text into the logs."""
    if request_id_header and len(request_id_header) <= 64:
        value = request_id_header.strip().lower().replace("-", "")
        if _HEX32.match(value) and value != _NO_TRACE:
            return value
    if traceparent and len(traceparent) <= 64:
        m = _TRACEPARENT.match(traceparent.strip().lower())
        if m and m.group(1) != _NO_TRACE:
            return m.group(1)
    return uuid.uuid4().hex


def valid_trace_id(value: object) -> str | None:
    return value if isinstance(value, str) and _HEX32.match(value) else None


@contextmanager
def job_context(
    job: str, run: str, trace: str | None = None, project: str | None = None
) -> Iterator[None]:
    """Tag every log line written while a job runs with its job, run, trace and project ids."""
    tokens = [
        (job_id, job_id.set(job)),
        (run_id, run_id.set(run)),
        (trace_id, trace_id.set(trace)),
        (project_id, project_id.set(project)),
    ]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


# Field names whose values are never written (defence in depth: callers pass ids and codes).
_SENSITIVE_KEY = re.compile(
    r"pass(word|wd|phrase)?$|secret|token|authori[sz]ation|cookie|api_?key|private_?key|"
    r"credential|signature|^dsn$|connection_?string|^sig$",
    re.IGNORECASE,
)


def _safe_fields(fields: dict[str, Any]) -> dict[str, Any]:
    return {k: (REDACTED if _SENSITIVE_KEY.search(k) else v) for k, v in fields.items()}


def mask_sensitive(fields: dict[str, Any]) -> dict[str, Any]:
    """``fields`` with values under sensitive-looking names replaced (logs and audit targets)."""
    return _safe_fields(fields)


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
        for key, var in CONTEXT_VARS:
            value = var.get()
            if value:
                out[key] = value
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):  # never overwrite the fixed keys
            out.update({k: v for k, v in _safe_fields(fields).items() if k not in out})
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
            line += " " + " ".join(f"{k}={v}" for k, v in _safe_fields(fields).items())
        return line


REDACTED = "[redacted]"
# Secret-shaped text, whatever wrote it: signed-URL parameters (S3 SigV4, Azure SAS, GCS),
# bearer tokens and passwords in URLs (ADR-027).
SECRET_PATTERNS = (
    (
        re.compile(
            r"(?i)\b((?:X-Amz-(?:Signature|Credential|Security-Token)|X-Goog-(?:Signature|"
            r"Credential)|Signature|sig|AWSAccessKeyId|access_token|id_token|code)=)[^&\s\"'<>]+"
        ),
        r"\1" + REDACTED,
    ),
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + REDACTED),
    (
        re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,20}://[^:/@\s\"']{1,256}):[^@\s\"'/]{1,256}@"),
        r"\1:" + REDACTED + "@",
    ),
)


def redact_text(line: str) -> str:
    for pattern, replacement in SECRET_PATTERNS:
        line = pattern.sub(replacement, line)
    return line


def secret_values(settings: Settings) -> list[str]:
    """Every configured secret value, for log redaction (ADR-025). Longest first, so a URL
    is masked whole before its password part."""
    from urllib.parse import unquote, urlsplit  # noqa: PLC0415

    values = [
        settings.service_token,
        settings.oidc_client_secret,
        settings.s3_secret_access_key,
        settings.backup_s3_secret_access_key,
        settings.audit_s3_secret_access_key,
        settings.audit_signing_key,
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
    """Masks known secret values anywhere in a formatted line, exception text included, and
    secret-shaped text (``SECRET_PATTERNS``).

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
        return redact_text(line)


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


class Gauge:
    """A value set in process (slots in use, for example)."""

    def __init__(self, name: str, help_text: str) -> None:
        self.name, self.help = name, help_text
        self._values: dict[Labels, float] = {}
        self._lock = threading.Lock()

    def set(self, value: float, **labels: str) -> None:
        with self._lock:
            self._values[_labels(labels)] = value

    def add(self, amount: float, **labels: str) -> None:
        key = _labels(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} gauge"]
        lines += [f"{self.name}{_fmt_labels(k)} {_num(v)}" for k, v in items]
        return lines


def process_stats() -> dict[str, float]:
    """This process: CPU seconds (every platform), and on Linux resident and virtual memory,
    open and maximum file descriptors and threads. Missing values are left out, not 0."""
    times = os.times()
    out: dict[str, float] = {"cpu_seconds": times.user + times.system}
    posix: Any = os  # sysconf and resource exist on POSIX only
    try:
        page = posix.sysconf("SC_PAGE_SIZE")
        with open("/proc/self/statm", encoding="ascii") as fh:
            size, resident = (int(v) for v in fh.read().split()[:2])
        out["resident_bytes"], out["virtual_bytes"] = resident * page, size * page
        out["open_fds"] = float(len(os.listdir("/proc/self/fd")))
        with open("/proc/self/status", encoding="ascii") as fh:
            for row in fh:
                if row.startswith("Threads:"):
                    out["threads"] = float(row.split()[1])
    except (OSError, ValueError, AttributeError):
        pass  # not Linux
    try:
        resource: Any = importlib.import_module("resource")  # POSIX only
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        if soft != resource.RLIM_INFINITY:
            out["max_fds"] = float(soft)
    except ImportError:
        pass
    return out


_PROCESS_SERIES = (
    ("cpu_seconds", "process_cpu_seconds_total", "counter", "User and system CPU time."),
    ("resident_bytes", "process_resident_memory_bytes", "gauge", "Resident memory."),
    ("virtual_bytes", "process_virtual_memory_bytes", "gauge", "Virtual memory size."),
    ("open_fds", "process_open_fds", "gauge", "Open file descriptors."),
    ("max_fds", "process_max_fds", "gauge", "Maximum open file descriptors."),
    ("threads", "process_threads", "gauge", "Operating-system threads."),
)


def process_lines() -> list[str]:
    """The standard Prometheus ``process_*`` series for this process (names as the official
    client libraries use them, so ready-made dashboards work)."""
    stats = process_stats()
    lines: list[str] = []
    for key, name, kind, help_text in _PROCESS_SERIES:
        if key in stats:
            lines += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
            lines.append(f"{name} {_num(stats[key])}")
    lines += [
        "# HELP process_start_time_seconds Start time of the process (Unix seconds).",
        "# TYPE process_start_time_seconds gauge",
        f"process_start_time_seconds {_num(round(PROCESS_START, 3))}",
    ]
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

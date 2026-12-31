"""Multi-user load test of a server-mode deployment on this computer (P8.5).

Starts real processes: ``--api`` API processes (uvicorn, server mode, JSON logs) behind a
round-robin client, and ``--runners`` job runners, all on PostgreSQL metadata and S3-
compatible object storage (the Docker test services). Then simulates signed-in users, each
with their own project, who browse, preview, profile, run read-only SQL, upload and import
CSV files and load a REST connector source, with think time between actions.

    docker compose -f deploy/test/compose.yaml up -d --wait postgres s3
    uv run python scripts/load_test.py --users 10 --users 25 --users 50 --duration 120 \
        --out docs/benchmarks/load-test.json

Reports, per user level: requests per second, latency percentiles per operation, the error
rate, and job queue delay (created -> started, from the job records) and end-to-end job time.

What it does not measure: the Next.js BFF and reverse proxy in front of the API (requests
go straight to the API with the service token and a session cookie, as the BFF sends
them), sign-in through a real identity provider (sessions are created directly in the
database), browsers, and networks between hosts. Numbers are for this computer only.

All data is synthetic (``examples/synthetic``). The database and key prefix it creates are
removed at the end unless ``--keep``.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import platform
import random
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import boto3
import httpx
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from axiom_api.persistence.db import PgOptions, make_postgres_engine, make_session_factory
from axiom_api.persistence.migrate import upgrade
from axiom_api.persistence.models import User, UserSession
from axiom_api.persistence.pg_roles import apply_grants

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples" / "synthetic"))
sys.path.insert(0, str(ROOT))
from commercial import generate_orders  # noqa: E402

from tests import pg_provision  # noqa: E402

# The test database listens on loopback without TLS (deploy/test/compose.yaml).
LOOPBACK = PgOptions(allow_loopback_plaintext=True)

DEFAULT_DB = "postgresql://axiom:test-only-password@127.0.0.1:55432/axiom"
DEFAULT_S3 = "http://127.0.0.1:58333"
ISSUER = "http://127.0.0.1:8180/realms/axiom-load"  # never contacted: sessions are made here
SQL = "SELECT region, channel, count(*) AS orders, sum(amount) AS revenue FROM o GROUP BY 1, 2"
OPS = {  # operation -> weight in the user mix
    "list_projects": 12,
    "list_datasets": 10,
    "preview": 22,
    "profile": 10,
    "sql": 20,
    "list_jobs": 8,
    "import_csv": 6,  # job: import + chained profile
    "profile_run": 6,  # job
    "connector_load": 6,  # job
}


# --- a small REST source (synthetic rows) --------------------------------------------------
class _Rest(BaseHTTPRequestHandler):
    rows = [{"id": i, "name": f"item {i}", "score": i % 17} for i in range(1, 501)]

    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        body = json.dumps(self.rows).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# --- deployment -----------------------------------------------------------------------------
@dataclass
class Deployment:
    env: dict[str, str]
    ports: list[int]
    database: str
    admin_url: str
    procs: list[subprocess.Popen[bytes]] = field(default_factory=list)
    logs: list[Any] = field(default_factory=list)


def _admin(admin_url: str) -> Any:
    url = make_url(admin_url).set(drivername="postgresql+pg8000")
    return create_engine(url, isolation_level="AUTOCOMMIT")


def start(args: argparse.Namespace, work: Path) -> Deployment:
    database = f"axiom_load_{uuid.uuid4().hex[:12]}"
    admin = _admin(args.database_url)
    with admin.connect() as conn:
        # ADR-023, as in production: an owner role migrates, the APIs run as the app role and
        # the runners as the worker role.
        pg_provision.ensure_roles(conn)
        pg_provision.create_database(conn, database)
    admin.dispose()
    owner_url = pg_provision.role_url(args.database_url, database, pg_provision.OWNER)
    url = pg_provision.role_url(args.database_url, database, pg_provision.APP)
    worker_url = pg_provision.role_url(args.database_url, database, pg_provision.WORKER)
    engine = make_postgres_engine(owner_url, LOOPBACK)
    upgrade(engine)  # once, before several API processes start
    with engine.begin() as conn:
        apply_grants(conn, app_role=pg_provision.APP, worker_role=pg_provision.WORKER)
    engine.dispose()

    ports = [_free_port() for _ in range(args.api)]
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("AXIOM_")},
        "AXIOM_HOME": str(work / "home"),
        "AXIOM_AUTH": "oidc",
        "AXIOM_PUBLIC_URL": "http://127.0.0.1:3000",
        "AXIOM_ALLOW_LOOPBACK_HTTP": "1",  # one computer, no TLS proxy
        "AXIOM_OIDC_ISSUER": ISSUER,
        "AXIOM_OIDC_CLIENT_ID": "axiom-load",
        "AXIOM_SERVICE_TOKEN": secrets.token_urlsafe(32),
        "AXIOM_METRICS_TOKEN": secrets.token_urlsafe(32),
        "AXIOM_SIGNING_KEY": base64.b64encode(os.urandom(32)).decode(),
        "AXIOM_SECRETS_KEY": base64.b64encode(os.urandom(32)).decode(),
        "AXIOM_ALLOW_TEST_SECRETS": "1",  # the test services' passwords are marked test-only
        "AXIOM_ALLOW_UNSANDBOXED_JOBS": "1",  # Windows and CI hosts lack the production runner
        "AXIOM_DATABASE_URL": url,
        "AXIOM_DATABASE_MIGRATIONS": "external",
        "AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT": "1",
        "AXIOM_S3_BUCKET": args.s3_bucket,
        "AXIOM_S3_PREFIX": f"load-{uuid.uuid4().hex[:12]}/",
        "AXIOM_S3_ENDPOINT": args.s3_endpoint,
        "AXIOM_S3_REGION": "us-east-1",
        "AXIOM_S3_ACCESS_KEY_ID": args.s3_access_key_id,
        "AXIOM_S3_SECRET_ACCESS_KEY": args.s3_secret_access_key,
        "AXIOM_S3_SSE": args.s3_sse,
        "AXIOM_S3_ALLOW_LOOPBACK_HTTP": "1",  # the test service listens on 127.0.0.1
        "AXIOM_CONNECTOR_ALLOWED_HOSTS": "127.0.0.1",
        "AXIOM_MAX_UPLOAD_BYTES": str(64 * 1024 * 1024),
        "AXIOM_LOG_FORMAT": "json",
        "AXIOM_LOG_LEVEL": "WARNING",
        "AXIOM_SCHEDULER": "off",
        "AXIOM_JOB_ISOLATION": "process",
    }
    _ensure_bucket(env)
    dep = Deployment(env=env, ports=ports, database=database, admin_url=args.database_url)
    logs = work / "logs"
    logs.mkdir(parents=True)
    for i, port in enumerate(ports):
        _spawn(dep, ["axiom-api"], {"AXIOM_API_PORT": str(port)}, logs / f"api-{i}.jsonl")
    for i in range(args.runners):
        worker = {"AXIOM_DATABASE_URL": worker_url}
        _spawn(dep, ["axiom-runner"], worker, logs / f"runner-{i}.jsonl")
    deadline = time.monotonic() + 90
    for port in ports:
        while True:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/api/v1/ready", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                stop(dep, keep=True)
                raise SystemExit(f"API on port {port} did not become ready; see {logs}")
            time.sleep(0.5)
    return dep


def _ensure_bucket(env: dict[str, str]) -> None:
    s3 = boto3.client(
        "s3",
        endpoint_url=env["AXIOM_S3_ENDPOINT"],
        region_name="us-east-1",
        aws_access_key_id=env["AXIOM_S3_ACCESS_KEY_ID"],
        aws_secret_access_key=env["AXIOM_S3_SECRET_ACCESS_KEY"],
    )
    names = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    if env["AXIOM_S3_BUCKET"] not in names:
        s3.create_bucket(Bucket=env["AXIOM_S3_BUCKET"])


def _spawn(dep: Deployment, cmd: list[str], extra: dict[str, str], log: Path) -> None:
    fh = log.open("wb")
    dep.logs.append(fh)
    exe = Path(sys.executable).with_name(cmd[0] + (".exe" if os.name == "nt" else ""))
    dep.procs.append(
        subprocess.Popen(  # noqa: S603 - our own entry points
            [str(exe), *cmd[1:]], env={**dep.env, **extra}, stdout=fh, stderr=subprocess.STDOUT
        )
    )


def stop(dep: Deployment, *, keep: bool) -> None:
    for p in dep.procs:
        p.terminate()
    for p in dep.procs:
        try:
            p.wait(timeout=20)
        except subprocess.TimeoutExpired:
            p.kill()
    for fh in dep.logs:
        fh.close()
    if keep:
        return
    admin = _admin(dep.admin_url)
    with admin.connect() as conn:
        conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{dep.database}" WITH (FORCE)')
    admin.dispose()
    _drop_prefix(dep.env)


def _drop_prefix(env: dict[str, str]) -> None:
    s3 = boto3.client(
        "s3",
        endpoint_url=env["AXIOM_S3_ENDPOINT"],
        region_name="us-east-1",
        aws_access_key_id=env["AXIOM_S3_ACCESS_KEY_ID"],
        aws_secret_access_key=env["AXIOM_S3_SECRET_ACCESS_KEY"],
    )
    pages = s3.get_paginator("list_objects_v2").paginate(
        Bucket=env["AXIOM_S3_BUCKET"], Prefix=env["AXIOM_S3_PREFIX"]
    )
    for page in pages:
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=env["AXIOM_S3_BUCKET"], Delete={"Objects": keys})


# --- users ------------------------------------------------------------------------------------
def make_sessions(dep: Deployment, n: int, offset: int) -> list[str]:
    """Users and signed-in sessions, created the way a completed sign-in stores them."""
    engine = make_postgres_engine(dep.env["AXIOM_DATABASE_URL"], LOOPBACK)
    cookies = []
    now = dt.datetime.now(dt.UTC)
    with make_session_factory(engine)() as s:
        for i in range(offset, offset + n):
            user = User(
                id=str(uuid.uuid4()),
                issuer=ISSUER,
                subject=f"load-user-{i}",
                email=f"load-user-{i}@example.org",
                email_verified=True,
                name=f"Load user {i}",
            )
            token = secrets.token_urlsafe(32)
            s.add(user)
            s.flush()
            s.add(
                UserSession(
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    user_id=user.id,
                    expires_at=now + dt.timedelta(hours=8),
                )
            )
            cookies.append(f"axiom_session={token}")
        s.commit()
    engine.dispose()
    return cookies


@dataclass
class Stats:
    latency: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    errors: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    error_samples: list[str] = field(default_factory=list)
    queue_delay: list[float] = field(default_factory=list)
    job_total: list[float] = field(default_factory=list)
    job_exec: list[float] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, op: str, seconds: float, ok: bool, note: str = "") -> None:
        with self.lock:
            self.latency[op].append(seconds * 1000)
            if not ok:
                self.errors[op] += 1
                if len(self.error_samples) < 20:
                    self.error_samples.append(f"{op}: {note[:200]}")


class SimUser:
    def __init__(self, dep: Deployment, cookie: str, i: int, csv_path: Path, rest: str) -> None:
        self.i = i
        self.port = dep.ports[i % len(dep.ports)]
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{self.port}/api/v1",
            headers={"Authorization": f"Bearer {dep.env['AXIOM_SERVICE_TOKEN']}", "Cookie": cookie},
            timeout=120,
        )
        self.csv = csv_path
        self.rest = rest
        self.rng = random.Random(1000 + i)  # noqa: S311 - a reproducible workload
        self.pid = ""
        self.vid = ""
        self.source = ""

    def call(self, stats: Stats | None, op: str, method: str, url: str, **kw: Any) -> Any:
        t0 = time.perf_counter()
        try:
            r = self.http.request(method, url, **kw)
            ok = r.status_code < 400
            note = f"{r.status_code} {r.text[:120]}"
        except httpx.HTTPError as exc:
            r, ok, note = None, False, type(exc).__name__
        if stats is not None:
            stats.record(op, time.perf_counter() - t0, ok, note)
        if not ok:
            raise RuntimeError(f"{op}: {note}")
        return r.json() if r is not None else None

    def wait_job(self, stats: Stats | None, job: dict[str, Any], op: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        while True:
            j = self.call(None, "job_poll", "GET", f"/jobs/{job['id']}")
            if j["state"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(0.25)
            if time.perf_counter() - t0 > 600:
                raise RuntimeError(f"{op}: job did not finish")
        if stats is not None:
            with stats.lock:
                stats.job_total.append(time.perf_counter() - t0)
                if j["started_at"]:
                    created = dt.datetime.fromisoformat(j["created_at"])
                    began = dt.datetime.fromisoformat(j["started_at"])
                    stats.queue_delay.append(max(0.0, (began - created).total_seconds()))
                    if j["finished_at"]:
                        ended = dt.datetime.fromisoformat(j["finished_at"])
                        stats.job_exec.append(max(0.0, (ended - began).total_seconds()))
            if j["state"] != "succeeded":
                stats.record(op + "_job", time.perf_counter() - t0, False, str(j["error_code"]))
            else:
                stats.record(op + "_job", time.perf_counter() - t0, True)
        if j["state"] != "succeeded":
            raise RuntimeError(f"{op}: job {j['state']} {j['error_code']}")
        return dict(j)

    def import_csv(self, stats: Stats | None, name: str) -> str:
        up = self.call(
            stats,
            "upload",
            "POST",
            f"/projects/{self.pid}/uploads",
            content=self.csv.read_bytes(),
            headers={"Content-Type": "application/octet-stream", "X-Axiom-Filename": "orders.csv"},
        )
        ins = up["inspection"]
        cols = [
            {
                "source_index": c["index"],
                "name": c["suggested_name"],
                "logical_type": c["suggested_type"],
            }
            for c in ins["columns"]
        ]
        body = {
            "upload_id": up["id"],
            "dataset_name": name,
            "options": {"format": "csv", "dialect": ins["dialect"], "columns": cols},
        }
        job = self.call(stats, "import", "POST", f"/projects/{self.pid}/datasets/import", json=body)
        done = self.wait_job(stats, job, "import")
        return str(done["result"]["dataset_version_id"])

    def setup(self) -> None:
        self.pid = self.call(None, "", "POST", "/projects", json={"name": f"Load {self.i}"})["id"]
        self.vid = self.import_csv(None, "orders")
        while not self.http.get(f"/dataset-versions/{self.vid}/profile").is_success:
            time.sleep(0.5)  # the chained profile job
        secret = self.call(
            None, "", "POST", f"/projects/{self.pid}/secrets", json={"name": "rest", "value": "x"}
        )
        conn = self.call(
            None,
            "",
            "POST",
            f"/projects/{self.pid}/connections",
            json={
                "name": "REST",
                "config": {"kind": "rest", "base_url": self.rest},
                "secret_id": secret["id"],
            },
        )
        src = self.call(
            None,
            "",
            "POST",
            f"/connections/{conn['id']}/dataset-sources",
            json={"dataset_name": "Items", "source": {"kind": "rest", "path": "/items"}},
        )
        self.source = src["id"]

    def act(self, stats: Stats, op: str) -> None:
        if op == "list_projects":
            self.call(stats, op, "GET", "/projects")
        elif op == "list_datasets":
            self.call(stats, op, "GET", f"/projects/{self.pid}/datasets")
        elif op == "preview":
            offset = self.rng.randrange(0, 4000)
            self.call(
                stats,
                op,
                "GET",
                f"/dataset-versions/{self.vid}/preview",
                params={"offset": offset, "limit": 100},
            )
        elif op == "profile":
            self.call(stats, op, "GET", f"/dataset-versions/{self.vid}/profile")
        elif op == "sql":
            self.call(
                stats,
                op,
                "POST",
                f"/projects/{self.pid}/query-runs",
                json={"sql": SQL, "tables": [{"alias": "o", "dataset_version_id": self.vid}]},
            )
        elif op == "list_jobs":
            self.call(stats, op, "GET", f"/projects/{self.pid}/jobs")
        elif op == "import_csv":
            self.import_csv(stats, f"orders {self.rng.randrange(10**6)}")
        elif op == "profile_run":
            job = self.call(
                stats, op, "POST", f"/dataset-versions/{self.vid}/profile-runs", json={}
            )
            self.wait_job(stats, job, op)
        elif op == "connector_load":
            job = self.call(stats, op, "POST", f"/dataset-sources/{self.source}/runs")
            self.wait_job(stats, job, op)

    def loop(self, stats: Stats, until: float, think: tuple[float, float]) -> None:
        names, weights = zip(*OPS.items(), strict=True)
        while time.monotonic() < until:
            op = self.rng.choices(names, weights)[0]
            with suppress(RuntimeError):  # already recorded in stats
                self.act(stats, op)
            time.sleep(self.rng.uniform(*think))


# --- reporting --------------------------------------------------------------------------------
def pct(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile; None (not 0) when there are no samples."""
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, max(0, round(q * len(ordered) + 0.5) - 1))], 1)


def summarize(stats: Stats, users: int, seconds: float) -> dict[str, Any]:
    ops = {}
    total = errors = 0
    for op, values in sorted(stats.latency.items()):
        n, e = len(values), stats.errors.get(op, 0)
        total += n
        errors += e
        ops[op] = {
            "count": n,
            "errors": e,
            "p50_ms": pct(values, 0.5),
            "p95_ms": pct(values, 0.95),
            "p99_ms": pct(values, 0.99),
            "max_ms": round(max(values), 1),
        }
    qd = stats.queue_delay
    return {
        "users": users,
        "seconds": round(seconds, 1),
        "requests": total,
        "requests_per_s": round(total / seconds, 2) if seconds else None,
        "errors": errors,
        "error_rate": round(errors / total, 4) if total else None,
        "operations": ops,
        "jobs": {
            "count": len(stats.job_total),
            "queue_delay_p50_s": pct(qd, 0.5),
            "queue_delay_p95_s": pct(qd, 0.95),
            "queue_delay_max_s": round(max(qd), 2) if qd else None,
            "execution_p50_s": pct(stats.job_exec, 0.5),
            "execution_p95_s": pct(stats.job_exec, 0.95),
            "end_to_end_p50_s": pct(stats.job_total, 0.5),
            "end_to_end_p95_s": pct(stats.job_total, 0.95),
        },
        "error_samples": stats.error_samples,
    }


def _print(level: dict[str, Any]) -> None:
    print(
        f"\n== {level['users']} users, {level['seconds']} s: {level['requests']} requests "
        f"({level['requests_per_s']}/s), error rate {level['error_rate']}"
    )
    print(f"{'operation':<22}{'count':>7}{'err':>5}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}")
    for op, o in level["operations"].items():
        print(
            f"{op:<22}{o['count']:>7}{o['errors']:>5}{o['p50_ms']!s:>9}"
            f"{o['p95_ms']!s:>9}{o['p99_ms']!s:>9}"
        )
    j = level["jobs"]
    print(
        f"jobs: {j['count']}, queue delay p50 {j['queue_delay_p50_s']} s, "
        f"p95 {j['queue_delay_p95_s']} s, max {j['queue_delay_max_s']} s; "
        f"execution p50 {j['execution_p50_s']} s, p95 {j['execution_p95_s']} s; "
        f"end-to-end p50 {j['end_to_end_p50_s']} s, p95 {j['end_to_end_p95_s']} s"
    )
    for s in level["error_samples"][:5]:
        print("  error:", s)


def _keep_awake(on: bool) -> None:
    """Ask Windows not to sleep while the test runs (a sleeping computer invalidates it)."""
    if os.name != "nt":
        return
    import ctypes  # noqa: PLC0415 - Windows only

    es_continuous, es_system_required = 0x80000000, 0x00000001
    flags = es_continuous | (es_system_required if on else 0)
    ctypes.windll.kernel32.SetThreadExecutionState(flags)  # type: ignore[attr-defined]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--users", type=int, action="append", help="user level (repeatable)")
    p.add_argument("--duration", type=float, default=60, help="seconds per level")
    p.add_argument("--api", type=int, default=2, help="API processes")
    p.add_argument("--runners", type=int, default=2, help="runner processes")
    p.add_argument("--rows", type=int, default=20_000, help="rows in each synthetic CSV")
    p.add_argument("--think", type=float, nargs=2, default=(0.5, 2.0), metavar=("MIN", "MAX"))
    p.add_argument("--max-error-rate", type=float, help="exit 1 if any level is above this")
    p.add_argument("--out", type=Path, help="write the results as JSON")
    p.add_argument("--keep", action="store_true", help="keep the database, objects and logs")
    p.add_argument("--database-url", default=os.environ.get("AXIOM_TEST_DATABASE_URL", DEFAULT_DB))
    p.add_argument("--s3-endpoint", default=os.environ.get("AXIOM_TEST_S3_ENDPOINT", DEFAULT_S3))
    p.add_argument("--s3-bucket", default=os.environ.get("AXIOM_TEST_S3_BUCKET", "axiom-test"))
    p.add_argument(
        "--s3-access-key-id",
        default=os.environ.get("AXIOM_TEST_S3_ACCESS_KEY_ID", "axiom-test-access"),
    )
    p.add_argument(
        "--s3-secret-access-key",
        default=os.environ.get("AXIOM_TEST_S3_SECRET_ACCESS_KEY", "axiom-test-only-secret-key"),
    )
    p.add_argument(
        "--s3-sse",
        default=os.environ.get("AXIOM_TEST_S3_SSE", "AES256"),
        choices=("AES256", "none"),
        help="server-side encryption to request (ADR-024)",
    )
    args = p.parse_args()
    levels = args.users or [10]
    rest = ThreadingHTTPServer(("127.0.0.1", 0), _Rest)
    threading.Thread(target=rest.serve_forever, daemon=True).start()
    rest_url = f"http://127.0.0.1:{rest.server_address[1]}"
    work = Path(tempfile.mkdtemp(prefix="axiom-load-"))
    csv_path = generate_orders(work / "orders.csv", args.rows, seed=7)
    print(f"starting {args.api} API and {args.runners} runner processes (logs: {work / 'logs'})")
    _keep_awake(True)
    dep = start(args, work)
    results: list[dict[str, Any]] = []
    failed = False
    try:
        users: list[SimUser] = []
        for target in levels:
            if target > len(users):
                cookies = make_sessions(dep, target - len(users), len(users))
                base = len(users)
                new = [SimUser(dep, c, base + k, csv_path, rest_url) for k, c in enumerate(cookies)]
                t0 = time.perf_counter()
                threads = [threading.Thread(target=u.setup) for u in new]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                missing = [u.i for u in new if not u.source]
                if missing:
                    raise SystemExit(f"setup failed for users {missing[:5]}; see logs in {work}")
                users += new
                print(f"set up {len(new)} users in {time.perf_counter() - t0:.1f} s")
            stats = Stats()
            until = time.monotonic() + args.duration
            t0 = time.perf_counter()
            threads = [
                threading.Thread(target=u.loop, args=(stats, until, tuple(args.think)))
                for u in users[:target]
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            level = summarize(stats, target, time.perf_counter() - t0)
            # Users finish their last action after the deadline; far longer means the
            # computer slept or stalled, and the level's numbers are not valid.
            level["valid"] = level["seconds"] < args.duration * 3 + 300
            if not level["valid"]:
                print(f"level {target} took {level['seconds']} s: INVALID (sleep or stall?)")
                failed = True
            _print(level)
            results.append(level)
            if args.max_error_rate is not None and (level["error_rate"] or 0) > args.max_error_rate:
                failed = True
        m = httpx.get(
            f"http://127.0.0.1:{dep.ports[0]}/api/v1/metrics",
            headers={"Authorization": f"Bearer {dep.env['AXIOM_METRICS_TOKEN']}"},
            timeout=10,
        )
        metrics_ok = m.status_code == 200 and "axiom_http_requests_total" in m.text
        print(f"\n/metrics scrape: {'ok' if metrics_ok else 'FAILED'}")
        failed = failed or not metrics_ok
    finally:
        rest.shutdown()
        stop(dep, keep=args.keep)
        _keep_awake(False)
    if args.out:
        doc = {
            "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "machine": {
                "os": platform.platform(),
                "python": platform.python_version(),
                "cpus": os.cpu_count(),
            },
            "setup": {
                "api_processes": args.api,
                "runner_processes": args.runners,
                "csv_rows": args.rows,
                "think_s": list(args.think),
                "mix": OPS,
                "storage": "PostgreSQL + S3-compatible (Docker test services)",
            },
            "levels": results,
            "mean_error_rate": statistics.fmean(r["error_rate"] or 0 for r in results),
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

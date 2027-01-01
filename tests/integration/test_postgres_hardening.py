"""ADR-023: PostgreSQL hardening against a real server in Docker.

A PostgreSQL container is started with TLS only (``hostssl`` in its pg_hba.conf, no plaintext
entry) and a server certificate for 127.0.0.1 signed by a test CA made here. The production
script deploy/postgres/provision.sql creates the roles, database and schema exactly as an
operator would (through psql), and ``axiom-migrate`` creates the tables and grants. The tests
then check from the outside:

* TLS: verify-full against the CA file; an untrusted CA, the wrong host name and plaintext
  are all refused (by Axiom and by the server).
* Roles: the app role cannot change the schema, roles, the database, server files or the
  audit trail; the worker role cannot see identity, session, membership or audit tables.
* Start-up checks: superusers, administrative roles and table owners are refused.
* The API (app role) and runner (worker role, job in its own process) work end to end.
* Migrations: a deployment that ran as one role, at an older revision and holding data, moves
  to separated roles and the current schema with every row kept; concurrent migrations wait
  for each other.

Runs with the other Docker tests (``AXIOM_TEST_SERVICES=1``; the Linux CI job
``server-services``). Needs only the postgres image.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from axiom_api import admin
from axiom_api.main import create_app
from axiom_api.persistence import migrate
from axiom_api.persistence.db import PgOptions, make_postgres_engine
from axiom_api.persistence.migrate import SchemaNotCurrentError, current_revision, head_revision
from axiom_api.persistence.pg_roles import DatabaseRoleError
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, TOKEN

pytestmark = [
    pytest.mark.services,
    pytest.mark.skipif(
        os.environ.get("AXIOM_TEST_SERVICES") != "1" or shutil.which("docker") is None,
        reason="needs Docker and AXIOM_TEST_SERVICES=1",
    ),
]

ROOT = Path(__file__).resolve().parents[2]
PG_IMAGE = os.environ.get("AXIOM_TEST_POSTGRES_IMAGE", "postgres:18.7")
ADMIN_PASSWORD = "test-only-admin-password"
ROLE_PASSWORD = "test-only-role-password"
V1 = "/api/v1"
HBA = """\
local   all all              trust
hostssl all all 0.0.0.0/0    scram-sha-256
hostssl all all ::/0         scram-sha-256
"""


@dataclass
class Server:
    name: str
    port: int
    ca_file: Path
    other_ca_file: Path

    def url(self, role: str, database: str = "axiom", host: str = "127.0.0.1") -> str:
        password = ADMIN_PASSWORD if role == "postgres" else ROLE_PASSWORD
        return f"postgresql://{role}:{password}@{host}:{self.port}/{database}"

    def engine(self, role: str, database: str = "axiom", **kw: Any) -> Engine:
        opts = PgOptions(ca_file=str(self.ca_file), **kw)
        return make_postgres_engine(self.url(role, database), opts)

    def psql(self, script: Path, *variables: str, database: str = "postgres") -> str:
        args = [arg for v in variables for arg in ("-v", v)]
        done = subprocess.run(
            ["docker", "exec", "-i", self.name, "psql", "-X", "-q", "-U", "postgres",
             "-d", database, *args, "-f", "-"],
            input=script.read_text(encoding="utf-8"),
            capture_output=True, text=True, timeout=120, check=False,
        )  # fmt: skip
        if done.returncode != 0:
            raise RuntimeError(done.stderr)
        return done.stdout

    def admin_sql(self, *statements: str, database: str = "postgres") -> None:
        engine = create_engine(
            make_url(self.url("postgres", database)).set(drivername="postgresql+pg8000"),
            connect_args={"ssl_context": _context(self.ca_file)},
            isolation_level="AUTOCOMMIT",
        )
        try:
            with engine.connect() as conn:
                for statement in statements:
                    conn.exec_driver_sql(statement)
        finally:
            engine.dispose()

    def provision(self, database: str, *extra: str) -> None:
        self.psql(ROOT / "deploy/postgres/provision.sql", f"db={database}", *extra)
        self.admin_sql(
            *(
                f"ALTER ROLE {role} PASSWORD '{ROLE_PASSWORD}'"
                for role in ("axiom_owner", "axiom_app", "axiom_worker")
            )
        )


def _context(ca_file: Path) -> Any:
    from axiom_api.persistence.db import tls_context

    return tls_context(str(ca_file))


def _ca(name: str) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .sign(key, hashes.SHA256())
    )
    return cert, key


def _pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def _certificates(directory: Path) -> tuple[Path, Path]:
    """A test CA, a server certificate for 127.0.0.1 only (no DNS name), an unrelated CA."""
    ca, ca_key = _ca("Axiom test database CA")
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    server = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False
        )
        .add_extension(x509.ExtendedKeyUsage([x509.OID_SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    tls = directory / "tls"
    tls.mkdir()
    (tls / "server.crt").write_bytes(_pem(server))
    (tls / "server.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (tls / "pg_hba.conf").write_text(HBA, encoding="utf-8", newline="\n")
    (directory / "ca.pem").write_bytes(_pem(ca))
    other, _ = _ca("Some other CA")
    (directory / "other-ca.pem").write_bytes(_pem(other))
    return directory / "ca.pem", directory / "other-ca.pem"


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=300, check=check
    )


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    work = tmp_path_factory.mktemp("pg-tls")
    ca_file, other = _certificates(work)
    name = f"axiom-pg-tls-test-{uuid.uuid4().hex[:8]}"
    # The key must belong to the server's user with mode 0600: copied in at start, because a
    # bind mount from Windows or macOS cannot carry that ownership.
    start = (
        "mkdir -p /tls && cp /mnt/tls/* /tls/ && chown -R postgres:postgres /tls"
        " && chmod 600 /tls/server.key"
        " && exec docker-entrypoint.sh postgres -c ssl=on"
        " -c ssl_cert_file=/tls/server.crt -c ssl_key_file=/tls/server.key"
        " -c ssl_min_protocol_version=TLSv1.2 -c hba_file=/tls/pg_hba.conf"
        " -c password_encryption=scram-sha-256"
    )
    _docker(
        "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::5432",
        "-e", f"POSTGRES_PASSWORD={ADMIN_PASSWORD}",
        "-v", f"{work / 'tls'}:/mnt/tls:ro",
        "--entrypoint", "sh", PG_IMAGE, "-c", start,
    )  # fmt: skip
    try:
        out = _docker("port", name, "5432/tcp").stdout.strip().splitlines()[0]
        srv = Server(name, int(out.rsplit(":", 1)[1]), ca_file, other)
        deadline = time.monotonic() + 90
        while True:  # the entrypoint restarts the server once after initdb
            try:
                srv.admin_sql("SELECT 1")
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)
        srv.provision("axiom")
        yield srv
    finally:
        _docker("stop", "-t", "2", name, check=False)


def _settings(
    srv: Server, tmp_path: Path, role: str, database: str = "axiom", **kw: Any
) -> Settings:
    base = Settings(
        home=tmp_path / f"home-{role}",
        allowed_hosts=("testserver",),
        service_token=TOKEN,
        job_isolation="inline",
        database_url=srv.url(role, database),
        database_ca_file=str(srv.ca_file),
        database_migrations="external",
        database_app_role="axiom_app",
        database_worker_role="axiom_worker",
    )
    return replace(base, **kw).validated()


def _migrate_env(
    srv: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, database: str = "axiom"
) -> None:
    for key in [k for k in os.environ if k.startswith("AXIOM_")]:
        monkeypatch.delenv(key)
    env = {
        "AXIOM_HOME": str(tmp_path / "migrate-home"),
        "AXIOM_DATABASE_URL": srv.url("axiom_app", database),
        "AXIOM_DATABASE_MIGRATION_URL": srv.url("axiom_owner", database),
        "AXIOM_DATABASE_CA_FILE": str(srv.ca_file),
        "AXIOM_DATABASE_MIGRATIONS": "external",
        "AXIOM_DATABASE_APP_ROLE": "axiom_app",
        "AXIOM_DATABASE_WORKER_ROLE": "axiom_worker",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)


@pytest.fixture(scope="module")
def migrated(server: Server, tmp_path_factory: pytest.TempPathFactory) -> Server:
    """`axiom-migrate` run once, as an operator would, on the provisioned database."""
    mp = pytest.MonkeyPatch()
    try:
        _migrate_env(server, mp, tmp_path_factory.mktemp("migrate"))
        assert migrate.main(["--check"]) == 1  # nothing there yet
        assert migrate.main([]) == 0
        assert migrate.main(["--check"]) == 0
    finally:
        mp.undo()
    return server


# --- TLS ------------------------------------------------------------------------------------


def test_connections_are_tls_with_a_verified_certificate(migrated: Server) -> None:
    engine = migrated.engine("axiom_app")
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
            ).one()
        assert row[0] is True and row[1] in ("TLSv1.2", "TLSv1.3")
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("host", "which_ca", "error"),
    [
        ("127.0.0.1", "none", "certificate verify failed"),  # system store: not our CA
        ("127.0.0.1", "other", "certificate verify failed"),  # an untrusted CA
        ("localhost", "ours", "mismatch"),  # the certificate names 127.0.0.1 only
    ],
)
def test_untrusted_or_mismatched_certificates_are_refused(
    server: Server, host: str, which_ca: str, error: str
) -> None:
    ca = {"none": None, "other": str(server.other_ca_file), "ours": str(server.ca_file)}[which_ca]
    engine = make_postgres_engine(
        server.url("axiom_app", host=host), PgOptions(ca_file=ca, timeout_s=10)
    )
    try:
        with pytest.raises(Exception, match=error) as err, engine.connect():
            pass
        assert ROLE_PASSWORD not in str(err.value)
    finally:
        engine.dispose()


def test_the_server_refuses_plaintext_too(server: Server) -> None:
    """Defence in depth: even a client that skips TLS gets no session (hostssl only)."""
    engine = make_postgres_engine(
        server.url("axiom_app"), PgOptions(allow_loopback_plaintext=True, timeout_s=10)
    )
    try:
        with pytest.raises(Exception, match="no encryption"), engine.connect():
            pass
    finally:
        engine.dispose()


# --- roles and privileges -------------------------------------------------------------------

APP_REFUSED = [
    "CREATE TABLE evil (i int)",
    "DROP TABLE jobs",
    "ALTER TABLE jobs ADD COLUMN evil int",
    "CREATE INDEX evil ON jobs (id)",
    "TRUNCATE jobs",
    "CREATE FUNCTION evil() RETURNS int LANGUAGE sql AS 'SELECT 1'",
    "CREATE SCHEMA evil",
    "CREATE EXTENSION pgcrypto",
    "CREATE TEMP TABLE evil (i int)",
    "CREATE ROLE evil",
    "CREATE DATABASE evil",
    "ALTER ROLE axiom_app CREATEROLE",
    "SET ROLE axiom_owner",
    "ALTER SYSTEM SET work_mem = '1GB'",
    "COPY jobs TO PROGRAM 'id'",
    "COPY jobs TO '/tmp/jobs.csv'",
    "SELECT pg_read_file('/etc/passwd')",
    "UPDATE audit_events SET outcome = 'ok'",
    "DELETE FROM audit_events",
    "TRUNCATE audit_events",
    "UPDATE audit_checkpoints SET event_seq = 0",
    "DELETE FROM audit_checkpoints",
    "ALTER TABLE audit_events DISABLE TRIGGER USER",
    "SET axiom.audit_purge = 'on'; DELETE FROM audit_events",
    "UPDATE alembic_version SET version_num = 'x'",
    "DELETE FROM alembic_version",
]
REFUSAL = r"(?i)permission denied|must be owner|must be superuser|must have|only superusers"


@pytest.mark.parametrize("statement", APP_REFUSED)
def test_the_app_role_cannot_administer_the_database(migrated: Server, statement: str) -> None:
    engine = migrated.engine("axiom_app")
    try:
        # Autocommit: CREATE DATABASE and ALTER SYSTEM refuse to run in a transaction block,
        # which would hide whether the role itself is allowed to run them.
        with (
            pytest.raises(Exception, match=REFUSAL),
            engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn,
        ):
            conn.exec_driver_sql(statement)
    finally:
        engine.dispose()


WORKER_DENIED = [
    "users",
    "user_sessions",
    "auth_requests",
    "admin_grants",
    "project_members",
    "audit_events",
    "copilot_conversations",
    "copilot_messages",
    "copilot_actions",
]


def test_the_worker_role_sees_only_what_jobs_need(migrated: Server) -> None:
    engine = migrated.engine("axiom_worker")
    try:
        for table in WORKER_DENIED:
            with pytest.raises(Exception, match="permission denied"), engine.connect() as conn:
                conn.exec_driver_sql(f"SELECT count(*) FROM {table}")
        with engine.connect() as conn:
            for table in ("jobs", "runs", "artifacts", "datasets", "projects", "connector_secrets"):
                conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar()
        for statement in (
            "UPDATE connector_secrets SET ciphertext = ciphertext",
            "DELETE FROM artifact_signatures",
            "INSERT INTO projects (id) VALUES ('x')",
            "DELETE FROM projects",
        ):
            with pytest.raises(Exception, match="permission denied"), engine.begin() as conn:
                conn.exec_driver_sql(statement)
    finally:
        engine.dispose()


def test_startup_refuses_administrators_and_table_owners(migrated: Server, tmp_path: Path) -> None:
    ok = AppState.build(_settings(migrated, tmp_path, "axiom_app"))
    ok.engine.dispose()
    worker = AppState.build(_settings(migrated, tmp_path, "axiom_worker"), purpose="runner")
    worker.engine.dispose()
    with pytest.raises(DatabaseRoleError, match="owns") as owner:
        AppState.build(_settings(migrated, tmp_path, "axiom_owner"))
    assert ROLE_PASSWORD not in str(owner.value)
    suffix = uuid.uuid4().hex[:6]
    for role, grant, expected in (
        (f"evil_createdb_{suffix}", "ALTER ROLE {} CREATEDB", "CREATEDB"),
        (f"evil_files_{suffix}", "GRANT pg_read_server_files TO {}", "pg_read_server_files"),
        (f"evil_member_{suffix}", "GRANT axiom_owner TO {}", "owns"),  # inherits ownership
    ):
        migrated.admin_sql(
            f"CREATE ROLE {role} LOGIN PASSWORD '{ROLE_PASSWORD}'",
            grant.format(role),
            f"GRANT CONNECT ON DATABASE axiom TO {role}",
            f"ALTER ROLE {role} SET search_path = axiom",
        )
        with pytest.raises(DatabaseRoleError, match=expected):
            AppState.build(_settings(migrated, tmp_path, role))
    # A superuser is refused even when the API runs its own migrations ("startup").
    with pytest.raises(DatabaseRoleError, match="superuser"):
        AppState.build(_settings(migrated, tmp_path, "postgres", database_migrations="startup"))


def test_api_as_app_role_and_runner_as_worker_role(migrated: Server, tmp_path: Path) -> None:
    """The real separation: the import job runs in its own process as the worker role."""
    from tests.integration.test_api_workflows import ORDER_TYPES, _import

    api = AppState.build(_settings(migrated, tmp_path, "axiom_app"))
    shared_home = api.settings.home
    runner_settings = _settings(
        migrated, tmp_path, "axiom_worker", home=shared_home, job_isolation="process"
    )
    runner_state = AppState.build(runner_settings, purpose="runner")
    try:
        with TestClient(
            create_app(api.settings, api), headers={"Authorization": f"Bearer {TOKEN}"}
        ) as client:
            pid = client.post(f"{V1}/projects", json={"name": f"Roles {uuid.uuid4().hex[:6]}"})
            assert pid.status_code == 201, pid.text
            project = pid.json()["id"]
            ds = _import(
                client, Runner(runner_state), project, FIXTURES / "orders.csv", "orders",
                types=ORDER_TYPES,
            )  # fmt: skip
            version = ds["latest_version"]["id"]
            rows = client.get(f"{V1}/dataset-versions/{version}/preview?limit=3").json()["rows"]
            assert len(rows) == 3
    finally:
        api.engine.dispose()
        runner_state.engine.dispose()


def test_api_refuses_a_schema_that_is_not_current(migrated: Server, tmp_path: Path) -> None:
    """A new Axiom version started before axiom-migrate ran: refused, nothing changed."""
    head = head_revision()
    owner = migrated.engine("axiom_owner")
    try:
        with owner.begin() as conn:
            conn.exec_driver_sql(
                "UPDATE alembic_version SET version_num = '0016_artifact_signatures'"
            )
        with pytest.raises(SchemaNotCurrentError, match="0016_artifact_signatures"):
            AppState.build(_settings(migrated, tmp_path, "axiom_app"))
        assert current_revision(owner) == "0016_artifact_signatures"  # no DDL attempted
    finally:
        with owner.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :h"), {"h": head})
        owner.dispose()


def test_database_check_reports_role_tls_and_schema(
    migrated: Server,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _migrate_env(migrated, monkeypatch, tmp_path)
    capsys.readouterr()
    assert admin.main(["database-check"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["role"] == "axiom_app" and out["tls"] is True and out["problems"] == []
    assert out["schema"] == "axiom" and out["schema_revision"] == head_revision()
    assert out["extensions"] == [e for e in out["extensions"] if e.startswith("plpgsql")]
    assert ROLE_PASSWORD not in json.dumps(out)
    assert admin.main(["database-check", "--migration-role"]) == 0
    assert json.loads(capsys.readouterr().out)["owned_objects"] > 40
    # The owner's credentials in AXIOM_DATABASE_URL: reported, exit 1.
    monkeypatch.setenv("AXIOM_DATABASE_URL", migrated.url("axiom_owner"))
    assert admin.main(["database-check"]) == 1
    assert any("owns" in p for p in json.loads(capsys.readouterr().out)["problems"])


# --- migrations -----------------------------------------------------------------------------


def test_single_role_deployment_moves_to_separated_roles_keeping_its_data(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing deployment: one role created the tables in ``public`` and is one revision
    behind. provision.sql, transfer-ownership.sql and axiom-migrate move it to the separated
    roles and the current schema; every row is kept and the old role owns nothing."""
    db = "legacy"
    server.admin_sql(
        "DROP DATABASE IF EXISTS legacy WITH (FORCE)",
        "DROP ROLE IF EXISTS axiom_legacy",
        f"CREATE ROLE axiom_legacy LOGIN PASSWORD '{ROLE_PASSWORD}'",
        "CREATE DATABASE legacy OWNER axiom_legacy",
    )
    from alembic import command

    legacy = server.engine("axiom_legacy", db)
    try:
        command.upgrade(migrate._config(legacy), "0016_artifact_signatures")
        with legacy.begin() as conn:
            for i in range(25):
                conn.execute(
                    text(
                        "INSERT INTO projects (id, name, name_key, created_at, updated_at,"
                        " worker_pool) VALUES (:id, :n, :k, now(), now(), 'default')"
                    ),
                    {"id": f"00000000-0000-0000-0000-{i:012d}", "n": f"Old {i}", "k": f"old {i}"},
                )
                conn.execute(
                    text(
                        "INSERT INTO users (id, issuer, subject, email, email_verified,"
                        " created_at) VALUES (:id, 'https://idp.example.org', :s, :e, true,"
                        " now())"
                    ),
                    {
                        "id": f"10000000-0000-0000-0000-{i:012d}",
                        "s": f"sub-{i}",
                        "e": f"u{i}@x.org",
                    },
                )
        before = _dump(legacy)
        assert current_revision(legacy) == "0016_artifact_signatures"
    finally:
        legacy.dispose()

    server.provision(db, "schema=public")
    server.psql(
        ROOT / "deploy/postgres/transfer-ownership.sql",
        "schema=public", "from_role=axiom_legacy", "owner=axiom_owner",
        database=db,
    )  # fmt: skip
    # Before axiom-migrate has granted anything the API explains what to do.
    with pytest.raises(SchemaNotCurrentError, match="not been granted its privileges"):
        AppState.build(_settings(server, tmp_path, "axiom_app", db))
    _migrate_env(server, monkeypatch, tmp_path, db)
    assert migrate.main(["--check"]) == 1
    assert migrate.main([]) == 0
    assert migrate.main([]) == 0  # repeatable: a second run changes nothing
    app = AppState.build(_settings(server, tmp_path, "axiom_app", db))
    try:
        assert current_revision(app.engine) == head_revision()
        assert _dump(app.engine) == before  # every row kept
    finally:
        app.engine.dispose()
    owner = server.engine("axiom_owner", db)
    try:
        with owner.connect() as conn:
            legacy_owned = conn.exec_driver_sql(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
                " AND tableowner = 'axiom_legacy'"
            ).scalar()
        assert legacy_owned == 0
    finally:
        owner.dispose()


def _dump(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    queries = {
        "projects": "SELECT id, name, name_key FROM projects ORDER BY id",
        "users": "SELECT id, subject, email FROM users ORDER BY id",
    }
    with engine.connect() as conn:
        return {name: [tuple(r) for r in conn.execute(text(q))] for name, q in queries.items()}


def test_concurrent_migrations_wait_for_each_other(server: Server) -> None:
    server.admin_sql("DROP DATABASE IF EXISTS race WITH (FORCE)")
    server.provision("race")
    errors: list[BaseException] = []
    barrier = threading.Barrier(3)

    def run() -> None:
        engine = server.engine("axiom_owner", "race")
        try:
            barrier.wait()
            migrate.upgrade(engine)
        except BaseException as exc:  # noqa: BLE001 - collected for the assertion
            errors.append(exc)
        finally:
            engine.dispose()

    threads = [threading.Thread(target=run) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    engine = server.engine("axiom_owner", "race")
    try:
        assert current_revision(engine) == head_revision()
    finally:
        engine.dispose()


def test_provision_script_is_repeatable_and_refuses_administrators(server: Server) -> None:
    server.provision("axiom")  # a second run on the live database changes nothing
    with pytest.raises(RuntimeError, match="refusing: role postgres is a superuser"):
        server.psql(ROOT / "deploy/postgres/provision.sql", "db=axiom", "owner=postgres")
    with pytest.raises(RuntimeError, match="three different roles"):
        server.psql(ROOT / "deploy/postgres/provision.sql", "app=axiom_owner")
    with pytest.raises(RuntimeError, match="lower case"):
        server.psql(ROOT / "deploy/postgres/provision.sql", "worker=Evil")

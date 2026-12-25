"""P8.4 REST connector end to end: API -> runner job -> new dataset version.

A local fake API (plain HTTP on 127.0.0.1, which local mode allows, and HTTPS with a CA
generated here) stands in for a real service; no network access is needed.
"""

from __future__ import annotations

import datetime as dt
import json
import ssl
import threading
from collections.abc import Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from axiom_api.connectors import net_policy
from axiom_api.connectors.contracts import RestConfig, RestSource
from axiom_api.connectors.rest import RestAccess, RestClient, pages
from axiom_api.main import create_app
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.worker import Runner
from tests import server_storage
from tests.conftest import TOKEN, _local_settings, drain

SECRET = "tok-" + "s3cr3t" * 4


class FakeApi(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.items: list[dict[str, Any]] = [
            {"id": i, "name": f"item {i}", "updated": f"2026-01-0{i}", "tags": ["a"]}
            for i in range(1, 6)
        ]
        self.seen: list[tuple[str, str | None]] = []

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    server: FakeApi

    def log_message(self, *args: Any) -> None:
        pass

    def _json(self, body: Any, status: int = 200, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        auth = self.headers.get("Authorization")
        self.server.seen.append((self.path, auth))
        if parts.path.startswith("/v1") and auth != f"Bearer {SECRET}":
            self._json({"error": "unauthorized"}, 401)
            return
        items = self.server.items
        if "since" in q:
            items = [r for r in items if r["updated"] >= q["since"]]
        if parts.path in ("/v1", "/v1/"):
            self._json({"service": "fake"})
        elif parts.path == "/v1/pages":
            page, size = int(q.get("page", "1")), int(q.get("size", "2"))
            self._json({"data": items[(page - 1) * size : page * size]})
        elif parts.path == "/v1/cursor":
            start = int(q.get("cursor", "0"))
            nxt = start + 2 if start + 2 < len(items) else None
            self._json({"results": items[start : start + 2], "meta": {"next": nxt}})
        elif parts.path == "/v1/link":
            start = int(q.get("from", "0"))
            headers = {}
            if start + 2 < len(items):
                since = f"&since={q['since']}" if "since" in q else ""
                headers["Link"] = f'</v1/link?from={start + 2}{since}>; rel="next"'
            self._json(items[start : start + 2], headers=headers)
        elif parts.path == "/v1/elsewhere":
            self._json([], headers={"Link": '<http://127.0.0.2:1/x>; rel="next"'})
        elif parts.path == "/v1/redirect":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
        elif parts.path == "/v1/html":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html></html>")
        elif parts.path == "/v1/big":
            self._json({"data": [{"x": "y" * 1000}] * 2000})
        else:
            self._json({"error": "not found"}, 404)


def _serve(server: ThreadingHTTPServer) -> Iterator[None]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield
    server.shutdown()
    server.server_close()


@pytest.fixture
def api() -> Iterator[FakeApi]:
    server = FakeApi()
    yield from (server for _ in _serve(server))


# --- TLS with a CA made here -----------------------------------------------------------------
def _cert(
    subject: str, key: ec.EllipticCurvePrivateKey, issuer: x509.Name, signer: Any, ca: bool
) -> x509.Certificate:
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if not ca:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(subject)]), critical=False
        )
    return builder.sign(signer, hashes.SHA256())


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("pki")
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Axiom test CA")])
    ca = _cert("Axiom test CA", ca_key, ca_name, ca_key, ca=True)
    out = {"ca": d / "ca.pem"}
    out["ca"].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    for name in ("localhost", "other.invalid"):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = _cert(name, key, ca_name, ca_key, ca=False)
        pem = cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        out[name] = d / f"{name}.pem"
        out[name].write_bytes(pem)
    return out


def _tls_server(cert: Path) -> FakeApi:
    server = FakeApi()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def _access(settings: Settings, ca: Path | None = None, token: str | None = SECRET) -> RestAccess:
    return RestAccess(
        policy=net_policy(settings),
        token=token,
        timeout_s=10,
        ca_file=str(ca) if ca else None,
        max_response_bytes=1024 * 1024,
    )


def test_tls_is_verified_against_the_host_name_while_pinned_to_the_address(
    pki: dict[str, Path], settings: Settings
) -> None:
    for cert, ok in ((pki["localhost"], True), (pki["other.invalid"], False)):
        server = _tls_server(cert)
        for _ in _serve(server):
            port = server.server_address[1]
            cfg = RestConfig(kind="rest", base_url=f"https://localhost:{port}/v1")
            client = RestClient(cfg, _access(settings, pki["ca"]))
            try:
                if ok:
                    assert client.probe(cfg.base_url) == 200
                    # The request went to the checked address, with the name in the Host header.
                    assert server.seen[-1][0] == "/v1"
                else:
                    with pytest.raises(EngineError) as info:
                        client.probe(cfg.base_url)
                    assert info.value.code == "connector_tls_failed"
            finally:
                client.close()
    # Without the test CA the default trust store does not know this certificate.
    server = _tls_server(pki["localhost"])
    for _ in _serve(server):
        port = server.server_address[1]
        cfg = RestConfig(kind="rest", base_url=f"https://localhost:{port}/v1")
        client = RestClient(cfg, _access(settings))
        with pytest.raises(EngineError) as info:
            client.probe(cfg.base_url)
        assert info.value.code == "connector_tls_failed"
        client.close()


def _records(api: FakeApi, settings: Settings, source: dict[str, Any]) -> list[dict[str, Any]]:
    cfg = RestConfig(kind="rest", base_url=api.base + "/v1")
    client = RestClient(cfg, _access(settings))
    try:
        return [r for page in pages(client, RestSource.model_validate(source), None) for r in page]
    finally:
        client.close()


def _code(api: FakeApi, settings: Settings, source: dict[str, Any]) -> str:
    with pytest.raises(EngineError) as info:
        _records(api, settings, source)
    return info.value.code


def test_pagination_styles_and_refusals(api: FakeApi, settings: Settings) -> None:
    ids = [1, 2, 3, 4, 5]
    paged = {"style": "page", "page_param": "page", "size_param": "size", "size": 2}
    got = _records(
        api,
        settings,
        {"kind": "rest", "path": "/pages", "records_path": ["data"], "pagination": paged},
    )
    assert [r["id"] for r in got] == ids
    cursor = {"style": "cursor", "cursor_path": ["meta", "next"], "cursor_param": "cursor"}
    got = _records(
        api,
        settings,
        {"kind": "rest", "path": "/cursor", "records_path": ["results"], "pagination": cursor},
    )
    assert [r["id"] for r in got] == ids
    got = _records(
        api, settings, {"kind": "rest", "path": "/link", "pagination": {"style": "link"}}
    )
    assert [r["id"] for r in got] == ids
    assert all(auth == f"Bearer {SECRET}" for _, auth in api.seen)

    assert (
        _code(api, settings, {"kind": "rest", "path": "/redirect"}) == "connector_redirect_refused"
    )
    assert not any("meta-data" in path for path, _ in api.seen)
    assert (
        _code(
            api, settings, {"kind": "rest", "path": "/elsewhere", "pagination": {"style": "link"}}
        )
        == "connector_target_refused"
    )
    assert _code(api, settings, {"kind": "rest", "path": "/html"}) == "connector_not_json"
    assert _code(api, settings, {"kind": "rest", "path": "/big"}) == "connector_limit_exceeded"
    assert (
        _code(api, settings, {"kind": "rest", "path": "/pages", "records_path": ["nope"]})
        == "connector_bad_records"
    )
    assert _code(api, settings, {"kind": "rest", "path": "/missing"}) == "connector_http_error"
    loop = {"style": "page", "page_param": "page", "size_param": "size", "size": 1}
    assert (
        _code(
            api,
            settings,
            {
                "kind": "rest",
                "path": "/pages",
                "records_path": ["data"],
                "pagination": loop,
                "max_pages": 3,
            },
        )
        == "connector_limit_exceeded"
    )


# --- through the API and the runner ---------------------------------------------------------
def _project(client: TestClient, name: str = "Connectors") -> str:
    return str(client.post("/api/v1/projects", json={"name": name}).json()["id"])


def _job(client: TestClient, job_id: str) -> dict[str, Any]:
    return dict(client.get(f"/api/v1/jobs/{job_id}").json())


def test_rest_source_loads_versions_idempotently(
    api: FakeApi, client: TestClient, runner: Runner
) -> None:
    pid = _project(client)
    created = client.post(
        f"/api/v1/projects/{pid}/secrets", json={"name": "Fake API", "value": SECRET}
    )
    assert created.status_code == 201, created.text
    secret = created.json()
    assert SECRET not in created.text and "value" not in secret
    dup = client.post(f"/api/v1/projects/{pid}/secrets", json={"name": "fake api", "value": "x"})
    assert dup.status_code == 409

    conn = client.post(
        f"/api/v1/projects/{pid}/connections",
        json={
            "name": "Fake",
            "config": {"kind": "rest", "base_url": api.base + "/v1"},
            "secret_id": secret["id"],
        },
    )
    assert conn.status_code == 201, conn.text
    cid = conn.json()["id"]
    assert conn.json()["health_status"] == "unchecked"

    check = client.post(f"/api/v1/connections/{cid}/check")
    assert check.status_code == 202
    drain(runner)
    job = _job(client, check.json()["id"])
    assert job["state"] == "succeeded", job
    health = client.get(f"/api/v1/connections/{cid}").json()
    assert health["health_status"] == "ok"
    assert health["secret_name"] == "Fake API"

    bad_source = client.post(
        f"/api/v1/connections/{cid}/dataset-sources",
        json={
            "dataset_name": "Items",
            "source": {"kind": "table", "schema_name": "s", "table": "t"},
        },
    )
    assert bad_source.status_code == 422
    no_since = client.post(
        f"/api/v1/connections/{cid}/dataset-sources",
        json={
            "dataset_name": "Items",
            "source": {"kind": "rest", "path": "/link", "pagination": {"style": "link"}},
            "load": {"mode": "incremental", "key_columns": ["id"], "watermark_column": "updated"},
        },
    )
    assert no_since.json()["code"] == "source_invalid"
    src = client.post(
        f"/api/v1/connections/{cid}/dataset-sources",
        json={
            "dataset_name": "Items",
            "source": {
                "kind": "rest",
                "path": "/link",
                "pagination": {"style": "link"},
                "since_param": "since",
            },
            "load": {"mode": "incremental", "key_columns": ["id"], "watermark_column": "updated"},
        },
    )
    assert src.status_code == 201, src.text
    sid = src.json()["id"]

    first = client.post(f"/api/v1/dataset-sources/{sid}/runs").json()
    again = client.post(f"/api/v1/dataset-sources/{sid}/runs").json()
    assert again["id"] == first["id"]  # one load at a time per source
    drain(runner)
    job = _job(client, first["id"])
    assert job["state"] == "succeeded", job
    result = job["result"]
    assert result["rows"] == 5 and result["unchanged"] is False
    assert result["watermark"] == {"column": "updated", "type": "VARCHAR", "value": "2026-01-05"}
    dataset_id = result["dataset_id"]
    versions = client.get(f"/api/v1/datasets/{dataset_id}/versions").json()
    assert len(versions) == 1

    # Same source data: no new version.
    second = client.post(f"/api/v1/dataset-sources/{sid}/runs").json()
    drain(runner)
    result = _job(client, second["id"])["result"]
    assert result["unchanged"] is True and result["dataset_version_id"] is None
    assert "since=2026-01-05" in api.seen[-1][0]  # only rows from the watermark on

    # A changed row and a new one: a new version that keeps the untouched rows.
    api.items[1] = {**api.items[1], "name": "renamed", "updated": "2026-01-06"}
    api.items.append({"id": 6, "name": "item 6", "updated": "2026-01-07", "tags": []})
    third = client.post(f"/api/v1/dataset-sources/{sid}/runs").json()
    drain(runner)
    job = _job(client, third["id"])
    assert job["state"] == "succeeded", job["error_code"]
    result = job["result"]
    assert result["unchanged"] is False and result["rows"] == 6 and result["rows_read"] == 3
    versions = client.get(f"/api/v1/datasets/{dataset_id}/versions").json()
    assert len(versions) == 2
    listed = client.get(f"/api/v1/projects/{pid}/dataset-sources").json()
    assert listed[0]["last_version_id"] == result["dataset_version_id"]

    # The secret never leaves the runner: not in payloads, results or any API answer.
    for jid in (check.json()["id"], first["id"], second["id"], third["id"]):
        assert SECRET not in json.dumps(_job(client, jid))
    assert SECRET not in client.get(f"/api/v1/projects/{pid}/secrets").text

    # A rotated secret is used by the next job; a wrong one fails the check and the health.
    rotated = client.post(f"/api/v1/secrets/{secret['id']}/rotate", json={"value": "wrong"})
    assert rotated.status_code == 200
    failed = client.post(f"/api/v1/connections/{cid}/check").json()
    drain(runner)
    job = _job(client, failed["id"])
    assert job["state"] == "failed" and job["error_code"] == "connector_auth_failed"
    health = client.get(f"/api/v1/connections/{cid}").json()
    assert health["health_status"] == "failed"
    assert health["health_detail"]["code"] == "connector_auth_failed"


def test_connection_targets_are_checked_when_created(client: TestClient) -> None:
    pid = _project(client)
    meta = client.post(
        f"/api/v1/projects/{pid}/connections",
        json={"name": "Metadata", "config": {"kind": "rest", "base_url": "http://169.254.169.254"}},
    )
    assert meta.status_code == 422  # http is allowed on this computer only
    meta = client.post(
        f"/api/v1/projects/{pid}/connections",
        json={
            "name": "Metadata",
            "config": {"kind": "rest", "base_url": "https://169.254.169.254"},
        },
    )
    assert meta.json()["code"] == "connector_target_refused"
    assert meta.json()["details"]["reason"] == "link_local"
    other = _project(client, "Other")
    secret = client.post(
        f"/api/v1/projects/{other}/secrets", json={"name": "s", "value": "v"}
    ).json()
    cross = client.post(
        f"/api/v1/projects/{pid}/connections",
        json={
            "name": "Cross",
            "config": {"kind": "rest", "base_url": "https://example.com"},
            "secret_id": secret["id"],
        },
    )
    assert cross.status_code == 404  # another project's secret


@pytest.fixture
def process_settings(tmp_path: Path) -> Settings:
    return server_storage.apply(replace(_local_settings(tmp_path), job_isolation="process"))


def test_load_in_the_sandboxed_job_process(
    api: FakeApi, process_settings: Settings, tmp_path: Path
) -> None:
    """The runner decrypts the secret and the child gets it plus the source's port only."""
    state = AppState.build(process_settings)
    try:
        with TestClient(
            create_app(process_settings, state), headers={"Authorization": f"Bearer {TOKEN}"}
        ) as client:
            pid = _project(client)
            secret = client.post(
                f"/api/v1/projects/{pid}/secrets", json={"name": "k", "value": SECRET}
            ).json()
            cid = client.post(
                f"/api/v1/projects/{pid}/connections",
                json={
                    "name": "Fake",
                    "config": {"kind": "rest", "base_url": api.base + "/v1"},
                    "secret_id": secret["id"],
                },
            ).json()["id"]
            sid = client.post(
                f"/api/v1/connections/{cid}/dataset-sources",
                json={
                    "dataset_name": "Paged",
                    "source": {
                        "kind": "rest",
                        "path": "/pages",
                        "records_path": ["data"],
                        "pagination": {
                            "style": "page",
                            "page_param": "page",
                            "size_param": "size",
                            "size": 2,
                        },
                    },
                },
            ).json()["id"]
            job_id = client.post(f"/api/v1/dataset-sources/{sid}/runs").json()["id"]
            drain(Runner(state))
            job = _job(client, job_id)
            assert job["state"] == "succeeded", job
            assert job["result"]["rows"] == 5
            usage = client.get(f"/api/v1/runs/{job['run_id']}").json()["resource_usage"]
            assert usage["isolation"] == "process"
            if str(usage["sandbox"].get("mechanism", "")).startswith("landlock"):
                # Outgoing TCP was limited to the metadata/storage ports plus this source's.
                assert str(api.server_address[1]) in usage["sandbox"]["network"]
    finally:
        state.engine.dispose()

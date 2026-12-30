"""ADR-021: the production nginx configuration (deploy/nginx), run for real in Docker.

nginx starts with ``deploy/nginx/axiom.conf`` and its snippets unchanged, a self-signed test
certificate for ``axiom.example.org`` made here, and, in place of the Axiom web server, a stub
upstream on 127.0.0.1:3000 that echoes the request headers it received. The tests check the
behaviour from outside: http redirects, TLS versions, security headers, forwarding headers a
client cannot spoof, and paths that never reach the upstream (the API and metrics).

Runs with the other Docker tests (``AXIOM_TEST_SERVICES=1``; the Linux CI job
``server-services``). Needs only the nginx image, no network access during the test.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import ipaddress
import json
import os
import shutil
import socket
import ssl
import subprocess
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

pytestmark = [
    pytest.mark.services,
    pytest.mark.skipif(
        os.environ.get("AXIOM_TEST_SERVICES") != "1" or shutil.which("docker") is None,
        reason="needs Docker and AXIOM_TEST_SERVICES=1",
    ),
]

ROOT = Path(__file__).resolve().parents[2]
NGINX_IMAGE = os.environ.get("AXIOM_TEST_NGINX_IMAGE", "nginx:1.28-alpine")
HOST = "axiom.example.org"

# Stands in for the web server: echoes what it received, and sends its own copies of the
# security headers (as Next.js does) so the tests can check each appears once.
STUB = r"""
server {
    listen 127.0.0.1:3000;
    location / {
        add_header Strict-Transport-Security "max-age=1";
        add_header X-Content-Type-Options "nosniff";
        add_header Content-Security-Policy "default-src 'self'";
        add_header X-Powered-By "stub";
        default_type application/json;
        return 200 'ECHO';
    }
}
"""
ECHO = (
    '{"host":"$http_host","xff":"$http_x_forwarded_for","proto":"$http_x_forwarded_proto",'
    '"xfh":"$http_x_forwarded_host","forwarded":"$http_forwarded",'
    '"client_ip":"$http_x_axiom_client_ip","uri":"$request_uri"}'
)
STUB = STUB.replace("ECHO", ECHO)


@dataclass
class Proxy:
    http_port: int
    https_port: int
    ca_file: Path


@dataclass
class Reply:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> list[str]:
        return [v for k, v in self.headers if k.lower() == name.lower()]

    def json(self) -> dict[str, str]:
        data = json.loads(self.body)
        assert isinstance(data, dict)
        return data


def _certificate(directory: Path) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    (directory / "fullchain.pem").write_bytes(pem)
    (directory / "privkey.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return directory / "fullchain.pem"


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=180, check=check
    )


def _port(name: str, inner: int) -> int:
    out = _docker("port", name, f"{inner}/tcp").stdout.strip().splitlines()[0]
    return int(out.rsplit(":", 1)[1])


@pytest.fixture(scope="module")
def proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Proxy]:
    work = tmp_path_factory.mktemp("nginx")
    confd, tls = work / "conf.d", work / "tls"
    confd.mkdir()
    tls.mkdir()
    # The production file as shipped, plus the stub upstream; nothing else in conf.d (the
    # image's default.conf would be a second default server on port 80).
    shutil.copy(ROOT / "deploy/nginx/axiom.conf", confd / "axiom.conf")
    (confd / "zz-stub-upstream.conf").write_text(STUB, encoding="utf-8")
    ca = _certificate(tls)
    name = f"axiom-nginx-test-{uuid.uuid4().hex[:8]}"
    mounts = [
        f"{confd}:/etc/nginx/conf.d:ro",
        f"{ROOT / 'deploy/nginx/snippets'}:/etc/nginx/snippets:ro",
        f"{tls}:/etc/nginx/tls/{HOST}:ro",
    ]
    volume_args = [arg for m in mounts for arg in ("-v", m)]
    checked = _docker("run", "--rm", *volume_args, NGINX_IMAGE, "nginx", "-t", check=False)
    assert checked.returncode == 0, checked.stderr
    _docker(
        "run", "-d", "--rm", "--name", name,
        "-p", "127.0.0.1::80", "-p", "127.0.0.1::443",
        *volume_args, NGINX_IMAGE,
    )  # fmt: skip
    try:
        p = Proxy(_port(name, 80), _port(name, 443), ca)
        deadline = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", p.https_port), timeout=1).close()
                _https(p, "GET", "/")
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        yield p
    finally:
        _docker("stop", "-t", "2", name, check=False)


def _read(sock: socket.socket) -> Reply:
    data = b""
    while chunk := sock.recv(65536):
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = [tuple(x.strip() for x in line.split(":", 1)) for line in lines[1:] if ":" in line]
    return Reply(status, headers, body)  # type: ignore[arg-type]


def _request(method: str, path: str, host: str, extra: dict[str, str] | None) -> bytes:
    lines = [f"{method} {path} HTTP/1.1", f"Host: {host}", "Connection: close"]
    lines += [f"{k}: {v}" for k, v in (extra or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def _context(p: Proxy, *, maximum: ssl.TLSVersion | None = None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(p.ca_file))
    if maximum is not None:
        ctx.maximum_version = maximum
    return ctx


def _tls(p: Proxy, ctx: ssl.SSLContext, sni: str = HOST) -> tuple[ssl.SSLSocket, str | None]:
    raw = socket.create_connection(("127.0.0.1", p.https_port), timeout=10)
    try:
        sock = ctx.wrap_socket(raw, server_hostname=sni)
    except Exception:
        raw.close()
        raise
    return sock, sock.version()


def _https(
    p: Proxy,
    method: str,
    path: str,
    *,
    host: str = HOST,
    headers: dict[str, str] | None = None,
) -> Reply:
    sock, _ = _tls(p, _context(p))
    with sock:
        sock.sendall(_request(method, path, host, headers))
        return _read(sock)


def _http(p: Proxy, method: str, path: str, host: str = HOST) -> Reply:
    with socket.create_connection(("127.0.0.1", p.http_port), timeout=10) as sock:
        sock.sendall(_request(method, path, host, None))
        return _read(sock)


def test_http_is_redirected_to_the_canonical_https_address(proxy: Proxy) -> None:
    for method in ("GET", "HEAD", "POST"):
        r = _http(proxy, method, "/projects?tab=data")
        assert r.status == 308, method
        assert r.header("location") == [f"https://{HOST}/projects?tab=data"]
    # A spoofed Host never changes the target (no open redirect, no host-header poisoning).
    r = _http(proxy, "GET", "/x", host="evil.example")
    assert r.header("location") == [f"https://{HOST}/x"]
    # Nothing is proxied over plain http.
    assert b'"proto"' not in r.body


def test_tls_13_is_preferred_and_12_still_works(proxy: Proxy) -> None:
    sock, version = _tls(proxy, _context(proxy))
    sock.close()
    assert version == "TLSv1.3"
    sock, version = _tls(proxy, _context(proxy, maximum=ssl.TLSVersion.TLSv1_2))
    cipher = sock.cipher()
    sock.close()
    assert version == "TLSv1.2"
    assert cipher is not None
    assert cipher[0].startswith("ECDHE-") and ("GCM" in cipher[0] or "CHACHA20" in cipher[0])


@pytest.mark.filterwarnings("ignore:ssl.TLSVersion:DeprecationWarning")
def test_tls_below_12_is_refused(proxy: Proxy) -> None:
    ctx = _context(proxy, maximum=ssl.TLSVersion.TLSv1_1)
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except (ValueError, ssl.SSLError):
        pytest.skip("this client's TLS library cannot offer TLS 1.0/1.1 at all")
    with pytest.raises((ssl.SSLError, ConnectionError)):
        _tls(proxy, ctx)


def test_unknown_names_get_no_tls_handshake(proxy: Proxy) -> None:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with pytest.raises((ssl.SSLError, ConnectionError)):
        _tls(proxy, ctx, sni="evil.example")
    # Right name in TLS, another in Host: closed without a response, never proxied.
    sock, _ = _tls(proxy, _context(proxy))
    with sock:
        sock.sendall(_request("GET", "/", "evil.example", None))
        with contextlib.suppress(ConnectionResetError):
            assert sock.recv(65536) == b""


def test_security_headers_appear_exactly_once(proxy: Proxy) -> None:
    r = _https(proxy, "GET", "/")
    assert r.status == 200
    assert r.header("strict-transport-security") == ["max-age=31536000"]  # not the upstream's
    assert r.header("x-content-type-options") == ["nosniff"]
    assert r.header("x-frame-options") == ["DENY"]
    assert r.header("referrer-policy") == ["no-referrer"]
    assert r.header("content-security-policy") == ["default-src 'self'"]  # the web server's
    assert r.header("x-powered-by") == []
    assert r.header("server") == ["nginx"]  # no version


def test_forwarding_headers_cannot_be_spoofed(proxy: Proxy) -> None:
    r = _https(
        proxy,
        "GET",
        "/projects",
        headers={
            "X-Forwarded-For": "1.2.3.4",
            "X-Forwarded-Proto": "http",
            "X-Forwarded-Host": "evil.example",
            "Forwarded": "for=1.2.3.4;proto=http;host=evil.example",
            "X-Axiom-Client-Ip": "9.9.9.9",
        },
    )
    seen = r.json()
    assert seen["host"] == HOST
    assert seen["proto"] == "https"
    assert seen["xfh"] == "" and seen["forwarded"] == "" and seen["client_ip"] == ""
    assert "," not in seen["xff"] and seen["xff"] != "1.2.3.4"
    ipaddress.ip_address(seen["xff"])  # the address nginx itself saw


@pytest.mark.parametrize(
    "path",
    [
        "/api/axiom/metrics",
        "/api/axiom/Metrics",
        "/api/axiom/metrics/",
        "/api/axiom//metrics",
        "/api/axiom/%6detrics",
        "/api/v1/metrics",
        "/api/v1/projects",
    ],
)
def test_api_and_metrics_are_not_public(proxy: Proxy, path: str) -> None:
    r = _https(proxy, "GET", path)
    assert r.status == 404, path
    assert b'"uri"' not in r.body  # never reached the upstream


def test_the_bff_is_proxied(proxy: Proxy) -> None:
    assert _https(proxy, "GET", "/api/axiom/projects").json()["uri"] == "/api/axiom/projects"


def test_oversized_bodies_are_refused_before_the_upstream(proxy: Proxy) -> None:
    r = _https(
        proxy,
        "POST",
        "/api/axiom/projects/x/uploads",
        headers={"Content-Length": str(200 * 1024 * 1024), "Content-Type": "text/csv"},
    )
    assert r.status == 413
    assert r.json()["code"] == "payload_too_large"
    assert r.header("content-security-policy") == ["default-src 'none'; frame-ancestors 'none'"]
    assert r.header("strict-transport-security") == ["max-age=31536000"]

"""P8.1 server mode: OIDC sign-in, sessions, project roles, cross-project isolation, audit.

The provider is ``tests.fake_oidc`` (real RSA signatures and PKCE checks). A test against a
real provider (Keycloak) is in ``test_keycloak.py``.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, ProgrammingError

from axiom_api.admin import main as admin_cli
from axiom_api.auth.access import RESOLVERS, ROUTE_POLICY, decide, path_resources
from axiom_api.auth.audit import verify_chain
from axiom_api.auth.oidc import OidcClient
from axiom_api.errors import ApiError
from axiom_api.main import create_app
from axiom_api.persistence.db import make_session_factory, session_scope, utcnow
from axiom_api.persistence.models import AuditEvent, User, UserSession
from axiom_api.routes.auth import safe_return_to
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.worker import Runner
from tests import server_storage
from tests.conftest import FIXTURES, SERVER_KEYS, TOKEN, drain
from tests.fake_oidc import CLIENT_ID, ISSUER, FakeIdp
from tests.integration.test_api_decisions import TEMPLATE
from tests.integration.test_api_workflows import ORDER_TYPES, _import
from tests.server_storage import disable_audit_triggers

V1 = "/api/v1"
OPENAPI = Path(__file__).parents[2] / "apps" / "web" / "src" / "lib" / "api" / "openapi.json"


@pytest.fixture
def idp() -> FakeIdp:
    return FakeIdp()


@pytest.fixture
def server_settings(settings: Settings) -> Settings:
    return replace(
        settings,
        auth_mode="oidc",
        public_url="http://127.0.0.1:3000",
        allow_loopback_http=True,
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        admin_emails=("admin@example.org",),
        **SERVER_KEYS,
    ).validated()


@pytest.fixture
def sstate(server_settings: Settings, idp: FakeIdp) -> AppState:
    state = AppState.build(server_settings)
    state.oidc_client = OidcClient(server_settings, http=idp.http())
    return state


@pytest.fixture
def app_client(server_settings: Settings, sstate: AppState) -> Iterator[TestClient]:
    with TestClient(
        create_app(server_settings, sstate), headers={"Authorization": f"Bearer {TOKEN}"}
    ) as c:
        yield c


class As:
    """Requests from one browser: the cookies a BFF would forward."""

    def __init__(self, client: TestClient, cookie: str | None) -> None:
        self.client, self.cookie = client, cookie

    def _h(self, kw: dict[str, Any]) -> dict[str, Any]:
        headers = dict(kw.pop("headers", None) or {})
        if self.cookie:
            headers["cookie"] = self.cookie
        return kw | {"headers": headers}

    def get(self, url: str, **kw: Any) -> Any:
        return self.client.get(url, **self._h(kw))

    def post(self, url: str, **kw: Any) -> Any:
        return self.client.post(url, **self._h(kw))


def _set_cookies(res: Any) -> dict[str, str]:
    out = {}
    for raw in res.headers.get_list("set-cookie"):
        name, _, rest = raw.partition("=")
        out[name] = rest.split(";", 1)[0]
    return out


def start(client: TestClient, return_to: str | None = None) -> tuple[str, str]:
    """Begin sign-in: (authorization URL, login cookie)."""
    params = {"return_to": return_to} if return_to else {}
    res = client.get(f"{V1}/auth/login", params=params, follow_redirects=False)
    assert res.status_code == 302, res.text
    return res.headers["location"], _set_cookies(res)["axiom_login"]


def finish(client: TestClient, code: str, state: str, login_cookie: str | None) -> Any:
    headers = {"cookie": f"axiom_login={login_cookie}"} if login_cookie else {}
    return client.get(
        f"{V1}/auth/callback",
        params={"code": code, "state": state},
        headers=headers,
        follow_redirects=False,
    )


def sign_in(client: TestClient, idp: FakeIdp, who: str, *, verified: bool = True) -> As:
    url, login = start(client)
    code, st = idp.approve(
        url, sub=f"sub-{who}", email=f"{who}@example.org", verified=verified, name=who.title()
    )
    res = finish(client, code, st, login)
    assert res.status_code == 302 and res.headers["location"] == "/projects", res.headers
    return As(client, f"axiom_session={_set_cookies(res)['axiom_session']}")


def _ok(r: Any, status: int = 200) -> Any:
    assert r.status_code == status, r.text
    return r.json()


# --- sign-in ------------------------------------------------------------------------------


def test_sign_in_uses_pkce_binds_the_browser_and_creates_a_session(
    app_client: TestClient, idp: FakeIdp, sstate: AppState
) -> None:
    assert app_client.get(f"{V1}/auth/config").json() == {"mode": "oidc"}
    assert app_client.get(f"{V1}/me").status_code == 401
    url, login = start(app_client, return_to="/projects/x/lab?tab=1")
    q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert url.startswith(f"{ISSUER}/auth?")
    assert q["redirect_uri"] == "http://127.0.0.1:3000/api/axiom/auth/callback"
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert q["scope"] == "openid email profile" and len(q["state"]) >= 32 and len(q["nonce"]) >= 32
    code, st = idp.approve(url, "sub-alice", "Alice@Example.org", name="Alice")
    res = finish(app_client, code, st, login)
    assert res.status_code == 302 and res.headers["location"] == "/projects/x/lab?tab=1"
    raw = res.headers.get_list("set-cookie")
    session_cookie = next(c for c in raw if c.startswith("axiom_session="))
    assert (
        "HttpOnly" in session_cookie
        and "SameSite=lax" in session_cookie
        and "Path=/" in session_cookie
    )
    token = _set_cookies(res)["axiom_session"]
    me = _ok(app_client.get(f"{V1}/me", headers={"cookie": f"axiom_session={token}"}))
    assert me["user"]["email"] == "alice@example.org" and me["user"]["is_admin"] is False
    assert idp.token_requests[-1]["code_verifier"][0]  # PKCE verifier was sent
    with session_scope(sstate.sessions) as s:
        stored = s.scalars(select(UserSession)).one()
        assert stored.token_hash != token and len(stored.token_hash) == 64  # only a hash is kept
    # The same state cannot be used twice.
    assert "error=expired" in finish(app_client, code, st, login).headers["location"]


@pytest.mark.parametrize(
    "case",
    [
        "no_login_cookie",
        "other_browser",
        "bad_signature",
        "wrong_audience",
        "wrong_issuer",
        "wrong_nonce",
        "expired_token",
        "alg_none",
        "alg_hs256",
        "metadata_issuer",
    ],
)
def test_sign_in_rejects_forged_or_misdirected_responses(
    app_client: TestClient, idp: FakeIdp, sstate: AppState, case: str
) -> None:
    url, login = start(app_client)
    code, st = idp.approve(url, "sub-mallory", "mallory@example.org")
    cookie: str | None = login
    if case == "no_login_cookie":
        cookie = None
    elif case == "other_browser":
        _, cookie = start(app_client)
    elif case == "bad_signature":
        idp.tamper["sign"] = {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)}
    elif case == "wrong_audience":
        idp.tamper["claims"] = {"aud": "another-app"}
    elif case == "wrong_issuer":
        idp.tamper["claims"] = {"iss": "https://evil.example"}
    elif case == "wrong_nonce":
        idp.tamper["claims"] = {"nonce": "replayed"}
    elif case == "expired_token":
        idp.tamper["claims"] = {"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200}
    elif case == "alg_none":
        idp.tamper["token"] = jwt.encode(idp.codes[code]["claims"], None, algorithm="none")
    elif case == "alg_hs256":
        # A classic attack: HMAC "signed" with the public key as the secret.
        idp.tamper["token"] = jwt.encode(
            idp.codes[code]["claims"], "x" * 64, algorithm="HS256", headers={"kid": idp.kid}
        )
    elif case == "metadata_issuer":
        sstate.oidc_client = OidcClient(sstate.settings, http=idp.http())
        idp.tamper["metadata_issuer"] = "https://evil.example"
    res = finish(app_client, code, st, cookie)
    assert res.status_code == 302 and res.headers["location"].startswith("/sign-in?error="), case
    assert not any(c.startswith("axiom_session=") for c in res.headers.get_list("set-cookie"))
    with session_scope(sstate.sessions) as s:
        assert s.scalars(select(UserSession)).first() is None
        failed = s.scalars(select(AuditEvent).where(AuditEvent.action == "sign_in")).all()
        assert failed and failed[-1].outcome == "failed"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("/projects/1", "/projects/1"),
        ("https://evil.example", "/projects"),
        ("//evil.example", "/projects"),
        ("/\\evil.example", "/projects"),
        ("/a\r\nSet-Cookie: x", "/projects"),
        (None, "/projects"),
        ("projects", "/projects"),
    ],
)
def test_return_to_stays_on_this_site(value: str | None, expected: str) -> None:
    assert safe_return_to(value) == expected


def test_allowed_domains_and_unverified_addresses(
    server_settings: Settings, idp: FakeIdp, tmp_path: Path
) -> None:
    settings = replace(server_settings, home=tmp_path / "h2", oidc_allowed_domains=("example.org",))
    state = AppState.build(settings)
    state.oidc_client = OidcClient(settings, http=idp.http())
    with TestClient(create_app(settings, state), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        for email, verified in (("eve@other.org", True), ("eve@example.org", False)):
            url, login = start(c)
            code, st = idp.approve(url, "sub-eve", email, verified=verified)
            assert "error=not_allowed" in finish(c, code, st, login).headers["location"]
        sign_in(c, idp, "bob")


def test_sessions_expire_idle_out_revoke_and_disabled_users_are_signed_out(
    app_client: TestClient, idp: FakeIdp, sstate: AppState
) -> None:
    alice = sign_in(app_client, idp, "alice")
    assert alice.get(f"{V1}/me").status_code == 200
    with session_scope(sstate.sessions) as s:
        s.execute(
            text("UPDATE user_sessions SET last_seen_at = :t"),
            {"t": (utcnow() - dt.timedelta(hours=2)).replace(tzinfo=None)},
        )
    assert alice.get(f"{V1}/me").status_code == 401  # idle for longer than 60 minutes
    bob = sign_in(app_client, idp, "bob")
    with session_scope(sstate.sessions) as s:
        s.execute(
            text("UPDATE user_sessions SET expires_at = :t"),
            {"t": (utcnow() - dt.timedelta(seconds=1)).replace(tzinfo=None)},
        )
    assert bob.get(f"{V1}/me").status_code == 401  # past the 12-hour maximum
    carol = sign_in(app_client, idp, "carol")
    assert _ok(carol.post(f"{V1}/auth/logout"))["signed_out"] is True
    assert carol.get(f"{V1}/me").status_code == 401
    dave = sign_in(app_client, idp, "dave")
    with session_scope(sstate.sessions) as s:
        s.scalars(select(User).where(User.email == "dave@example.org")).one().disabled_at = utcnow()
    assert dave.get(f"{V1}/me").status_code == 401
    url, login = start(app_client)
    code, st = idp.approve(url, "sub-dave", "dave@example.org")
    assert "error=disabled" in finish(app_client, code, st, login).headers["location"]
    assert As(app_client, "axiom_session=" + "x" * 43).get(f"{V1}/me").status_code == 401


# --- roles and isolation ------------------------------------------------------------------


def test_roles_viewer_editor_owner_and_the_last_owner(app_client: TestClient, idp: FakeIdp) -> None:
    alice, bob = sign_in(app_client, idp, "alice"), sign_in(app_client, idp, "bob")
    pid = _ok(alice.post(f"{V1}/projects", json={"name": "Alice's"}), 201)["id"]
    assert _ok(alice.get(f"{V1}/projects"))["items"][0]["role"] == "owner"
    # Names are unique per creator: Bob's identical name neither fails nor reveals Alice's.
    _ok(bob.post(f"{V1}/projects", json={"name": "alice's"}), 201)
    assert alice.post(f"{V1}/projects", json={"name": "ALICE'S"}).status_code == 409
    bob_projects = _ok(bob.get(f"{V1}/projects"))
    assert bob_projects["total"] == 1 and bob_projects["items"][0]["id"] != pid
    assert bob.get(f"{V1}/projects/{pid}").status_code == 404  # existence is not revealed
    assert bob.post(f"{V1}/projects/{pid}/workflows", json={"name": "x"}).status_code == 404
    unknown = alice.post(
        f"{V1}/projects/{pid}/members", json={"email": "nobody@example.org", "role": "viewer"}
    )
    assert unknown.status_code == 404 and unknown.json()["code"] == "user_not_found"

    members = _ok(
        alice.post(
            f"{V1}/projects/{pid}/members", json={"email": "BOB@example.org", "role": "viewer"}
        )
    )
    assert {m["email"]: m["role"] for m in members} == {
        "alice@example.org": "owner",
        "bob@example.org": "viewer",
    }
    assert _ok(bob.get(f"{V1}/projects/{pid}"))["role"] == "viewer"
    denied = bob.post(f"{V1}/projects/{pid}/workflows", json={"name": "x"})
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden"

    alice.post(f"{V1}/projects/{pid}/members", json={"email": "bob@example.org", "role": "editor"})
    _ok(bob.post(f"{V1}/projects/{pid}/workflows", json={"name": "x"}), 201)
    assert (
        bob.post(
            f"{V1}/projects/{pid}/members", json={"email": "bob@example.org", "role": "owner"}
        ).status_code
        == 403
    )
    assert bob.get(f"{V1}/projects/{pid}/audit").status_code == 403
    # A connection decides which host receives a secret: owners only (P8.4).
    secret = alice.post(f"{V1}/projects/{pid}/secrets", json={"name": "s", "value": "v"})
    sid = _ok(secret, 201)["id"]
    assert "v" not in {k for k in secret.json()}  # never echoed back
    rest = {"kind": "rest", "base_url": "https://example.com"}
    for path, body in (
        (f"/projects/{pid}/secrets", {"name": "mine", "value": "x"}),
        (f"/secrets/{sid}/rotate", {"value": "x"}),
        (f"/projects/{pid}/connections", {"name": "c", "config": rest, "secret_id": sid}),
    ):
        refused = bob.post(f"{V1}{path}", json=body)
        assert refused.status_code == 403, path
    assert [s["name"] for s in _ok(bob.get(f"{V1}/projects/{pid}/secrets"))] == ["s"]

    alice_id = next(m["user_id"] for m in members if m["email"] == "alice@example.org")
    last = alice.post(
        f"{V1}/projects/{pid}/members", json={"email": "alice@example.org", "role": "editor"}
    )
    assert last.status_code == 409 and last.json()["code"] == "last_owner"
    assert (
        alice.post(f"{V1}/projects/{pid}/members/remove", json={"user_id": alice_id}).status_code
        == 409
    )
    bob_id = next(m["user_id"] for m in members if m["email"] == "bob@example.org")
    _ok(alice.post(f"{V1}/projects/{pid}/members/remove", json={"user_id": bob_id}))
    assert bob.get(f"{V1}/projects/{pid}").status_code == 404


def _resources(alice: As, runner: Runner, pid: str, sstate: AppState) -> dict[str, str]:
    """One real resource of (almost) every kind in Alice's project."""
    ds = _import(alice, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)  # type: ignore[arg-type]
    vid = ds["latest_version"]["id"]
    job = _ok(
        alice.post(
            f"{V1}/dataset-versions/{vid}/analysis-runs",
            json={"method_id": "desc.summary", "config": {"variables": [{"column": "amount"}]}},
        ),
        202,
    )
    drain(runner)
    result = _ok(alice.get(f"{V1}/jobs/{job['id']}"))
    wf = _ok(alice.post(f"{V1}/projects/{pid}/workflows", json={"name": "W"}), 201)
    doc = {
        "graph": {
            "nodes": [
                {
                    "id": "src",
                    "type": "dataset.source",
                    "version": 1,
                    "config": {"dataset_version_id": vid},
                }
            ],
            "edges": [],
        }
    }
    rev = _ok(alice.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": doc}), 201)
    dm = _ok(
        alice.post(
            f"{V1}/projects/{pid}/decision-models", json={"name": "Mix", "template": TEMPLATE}
        ),
        201,
    )
    dj = _ok(
        alice.post(f"{V1}/decision-models/{dm['id']}/runs", json={"config": {"kind": "solve"}}), 202
    )
    drain(runner)
    report = _ok(
        alice.post(
            f"{V1}/projects/{pid}/reports",
            json={"definition": {"title": "R", "sections": [{"kind": "text", "body": "hello"}]}},
        ),
        201,
    )
    up = alice.post(
        f"{V1}/projects/{pid}/uploads",
        content=b"a,b\n1,2\n",
        headers={"Content-Type": "application/octet-stream", "X-Axiom-Filename": "t.csv"},
    ).json()
    secret = _ok(alice.post(f"{V1}/projects/{pid}/secrets", json={"name": "k", "value": "v"}), 201)
    # A public address literal: checked without a DNS lookup or a connection.
    rest = {"kind": "rest", "base_url": "https://93.184.215.14/v1"}
    conn = _ok(
        alice.post(
            f"{V1}/projects/{pid}/connections",
            json={"name": "c", "config": rest, "secret_id": secret["id"]},
        ),
        201,
    )
    source = _ok(
        alice.post(
            f"{V1}/connections/{conn['id']}/dataset-sources",
            json={"dataset_name": "From API", "source": {"kind": "rest"}},
        ),
        201,
    )
    ids = {
        "projects": pid,
        "secrets": secret["id"],
        "connections": conn["id"],
        "dataset-sources": source["id"],
        "datasets": ds["id"],
        "dataset-versions": vid,
        "jobs": job["id"],
        "runs": result["run_id"],
        "uploads": up["id"],
        "workflows": wf["id"],
        "workflow-revisions": rev["id"],
        "decision-models": dm["id"],
        "reports": report["id"],
    }
    with session_scope(sstate.sessions) as s:
        for collection, sql in {
            "artifacts": "SELECT id FROM artifacts WHERE project_id = :p",
            "analysis-results": "SELECT id FROM analysis_results WHERE project_id = :p",
            "decision-runs": "SELECT id FROM decision_runs WHERE project_id = :p",
        }.items():
            ids[collection] = s.execute(text(sql), {"p": pid}).scalars().first()
    assert all(ids.values()), ids
    _ = dj
    return ids


def test_every_route_refuses_people_outside_the_project(
    app_client: TestClient, idp: FakeIdp, sstate: AppState
) -> None:
    """Every route in the API schema, called by a signed-in non-member with ids from another
    project, returns 404 and the same error as for an id that does not exist."""
    runner = Runner(sstate)
    alice, mallory = sign_in(app_client, idp, "alice"), sign_in(app_client, idp, "mallory")
    pid = _ok(alice.post(f"{V1}/projects", json={"name": "Secret"}), 201)["id"]
    ids = _resources(alice, runner, pid, sstate)
    schema = json.loads(OPENAPI.read_text(encoding="utf-8"))
    checked = 0
    for path, ops in schema["paths"].items():
        template = path.removeprefix("/api/v1")
        resources = path_resources(template)
        if not resources:
            continue
        url = template
        for collection, param in re.findall(r"/([\w-]+)/\{(\w+)\}", template):
            value = (
                ids.get(collection, str(uuid.uuid4()))
                if (collection, param) in resources
                else ("1" if param == "number" else "table")
            )
            url = url.replace("{" + param + "}", value)
        for method in ops:
            res = getattr(mallory, method)(
                f"{V1}{url}", **({"json": {}} if method == "post" else {})
            )
            assert res.status_code == 404 and res.json()["code"] == "not_found", (
                method,
                path,
                res.text,
            )
            checked += 1
    assert checked >= 100
    with session_scope(sstate.sessions) as s:
        denied = s.scalars(select(AuditEvent).where(AuditEvent.outcome == "denied")).all()
        assert len(denied) >= checked


def test_every_route_has_an_access_rule() -> None:
    schema = json.loads(OPENAPI.read_text(encoding="utf-8"))
    for path, ops in schema["paths"].items():
        template = path.removeprefix("/api/v1")
        if template == "/health":
            continue
        for method in ops:
            key = f"{method.upper()} {template}"
            resources = path_resources(template)
            assert key in ROUTE_POLICY or resources, f"{key} has no access rule"
            for collection, _ in resources:
                assert collection in RESOLVERS, f"{key}: no resolver for {collection}"


def test_resources_from_two_projects_cannot_be_mixed(
    app_client: TestClient, idp: FakeIdp, sstate: AppState
) -> None:
    runner = Runner(sstate)
    alice, bob = sign_in(app_client, idp, "alice"), sign_in(app_client, idp, "bob")
    secret = _ok(alice.post(f"{V1}/projects", json={"name": "Secret"}), 201)["id"]
    ids = _resources(alice, runner, secret, sstate)
    own = _ok(bob.post(f"{V1}/projects", json={"name": "Bob's"}), 201)["id"]
    # Bob refers to Alice's resources in bodies of requests to his own project.
    doc = {
        "graph": {
            "nodes": [
                {
                    "id": "src",
                    "type": "dataset.source",
                    "version": 1,
                    "config": {"dataset_version_id": ids["dataset-versions"]},
                }
            ],
            "edges": [],
        }
    }
    wf = _ok(bob.post(f"{V1}/projects/{own}/workflows", json={"name": "Steal"}), 201)
    attempts = [
        bob.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": doc}),
        bob.post(
            f"{V1}/projects/{own}/query-runs",
            json={
                "sql": "SELECT * FROM t",
                "tables": [{"alias": "t", "dataset_version_id": ids["dataset-versions"]}],
            },
        ),
        bob.post(
            f"{V1}/projects/{own}/schedules",
            json={
                "name": "S",
                "target_kind": "workflow_revision",
                "target_id": ids["workflow-revisions"],
                "trigger": {"kind": "daily", "time": "08:00"},
                "timezone": "UTC",
            },
        ),
    ]
    # A report definition only stores ids (whether or not they exist); rendering is where
    # the content would be read, and rendering refuses anything outside the project.
    for kind, ref in (
        ("analysis_result", ids["analysis-results"]),
        ("decision_run", ids["decision-runs"]),
    ):
        section = {"kind": kind, "ref_id": ref}
        rep = _ok(
            bob.post(
                f"{V1}/projects/{own}/reports",
                json={"definition": {"title": "R", "sections": [section]}},
            ),
            201,
        )
        attempts.append(bob.post(f"{V1}/reports/{rep['id']}/renders", json={}))
    for res in attempts:
        assert res.status_code == 404 or (
            res.status_code == 422 and "does not exist in this project" in res.text
        ), res.text


def test_copilot_conversations_are_private(
    app_client: TestClient, idp: FakeIdp, sstate: AppState
) -> None:
    from tests.integration.test_copilot import Scripted, say

    sstate.ai_provider = Scripted([say("hello")])
    alice, bob = sign_in(app_client, idp, "alice"), sign_in(app_client, idp, "bob")
    pid = _ok(alice.post(f"{V1}/projects", json={"name": "Shared"}), 201)["id"]
    alice.post(f"{V1}/projects/{pid}/members", json={"email": "bob@example.org", "role": "editor"})
    dest = _ok(alice.get(f"{V1}/copilot/status"))["destination"]
    conv = _ok(
        alice.post(
            f"{V1}/projects/{pid}/copilot/conversations",
            json={"destination": dest, "consent": True},
        ),
        201,
    )
    assert bob.get(f"{V1}/copilot/conversations/{conv['id']}").status_code == 404
    assert (
        bob.post(
            f"{V1}/copilot/conversations/{conv['id']}/messages", json={"text": "hi"}
        ).status_code
        == 404
    )
    assert _ok(bob.get(f"{V1}/projects/{pid}/copilot/conversations")) == []
    assert len(_ok(alice.get(f"{V1}/projects/{pid}/copilot/conversations"))) == 1


# --- administrators and the audit log -----------------------------------------------------


def test_admins_and_project_creation_policy(
    app_client: TestClient, idp: FakeIdp, server_settings: Settings, sstate: AppState
) -> None:
    admin, alice = sign_in(app_client, idp, "admin"), sign_in(app_client, idp, "alice")
    assert _ok(admin.get(f"{V1}/me"))["user"]["is_admin"] is True
    assert _ok(admin.get(f"{V1}/admin/users"))["total"] == 2
    assert alice.get(f"{V1}/admin/users").status_code == 403
    assert alice.get(f"{V1}/admin/audit").status_code == 403
    # An unverified address on the admin list does not make someone an admin.
    url, login = start(app_client)
    code, st = idp.approve(url, "sub-fake-admin", "admin@example.org", verified=False)
    fake = As(
        app_client,
        f"axiom_session={_set_cookies(finish(app_client, code, st, login))['axiom_session']}",
    )
    assert _ok(fake.get(f"{V1}/me"))["user"]["is_admin"] is False
    sstate.settings = replace(server_settings, project_creators="admins")
    assert alice.post(f"{V1}/projects", json={"name": "Nope"}).status_code == 403
    _ok(admin.post(f"{V1}/projects", json={"name": "Yes"}), 201)


def test_stored_objects_are_reachable_only_through_project_membership(
    app_client: TestClient, idp: FakeIdp, sstate: AppState
) -> None:
    """ADR-024: no presigned URLs; content is served only by the API, per request, to members
    of the artifact's project (object storage included: the bucket is never exposed)."""
    runner = Runner(sstate)
    alice, mallory = sign_in(app_client, idp, "alice"), sign_in(app_client, idp, "mallory")
    pid = _ok(alice.post(f"{V1}/projects", json={"name": "Private"}), 201)["id"]
    ds = _import(alice, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)  # type: ignore[arg-type]
    art = ds["latest_version"]["normalized_artifact"]["id"]
    version = ds["latest_version"]["id"]
    got = alice.get(f"{V1}/artifacts/{art}/download")
    assert got.status_code == 200 and got.content
    for path in (
        f"{V1}/artifacts/{art}/download",
        f"{V1}/artifacts/{art}/signature",
        f"{V1}/dataset-versions/{version}/preview",
    ):
        denied = mallory.get(path)
        assert denied.status_code in (403, 404), path
        assert got.content[:64] not in denied.content
    location = got.headers.get("location", "") + got.headers.get("content-location", "")
    assert "X-Amz-" not in location and "Signature=" not in location


def test_audit_log_records_changes_denials_and_downloads_without_secrets(
    app_client: TestClient, idp: FakeIdp, sstate: AppState, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in server_storage.env_for(sstate.settings).items():
        monkeypatch.setenv(name, value)  # the CLI below reads storage settings from AXIOM_*
    runner = Runner(sstate)
    alice, mallory = sign_in(app_client, idp, "alice"), sign_in(app_client, idp, "mallory")
    pid = _ok(alice.post(f"{V1}/projects", json={"name": "Audited"}), 201)["id"]
    ds = _import(alice, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)  # type: ignore[arg-type]
    art = ds["latest_version"]["normalized_artifact"]["id"]
    assert alice.get(f"{V1}/artifacts/{art}/download").status_code == 200
    version = ds["latest_version"]["id"]
    assert alice.get(f"{V1}/dataset-versions/{version}/preview").status_code == 200
    assert alice.get(f"{V1}/dataset-versions/{version}/schema").status_code == 200
    mallory.get(f"{V1}/projects/{pid}")
    events = _ok(alice.get(f"{V1}/projects/{pid}/audit", params={"limit": 200}))["items"]
    actions = [(e["action"], e["outcome"], e["user"]) for e in events]
    assert ("POST /projects/{project_id}/uploads", "ok", "alice@example.org") in actions
    assert ("GET /artifacts/{artifact_id}/download", "ok", "alice@example.org") in actions
    # ADR-029: reading row values is data access; reading metadata is not recorded.
    assert ("GET /dataset-versions/{version_id}/preview", "ok", "alice@example.org") in actions
    assert not any(a == "GET /dataset-versions/{version_id}/schema" for a, _, _ in actions)
    everything = _ok(
        sign_in(app_client, idp, "admin").get(f"{V1}/admin/audit", params={"limit": 200})
    )["items"]
    assert ("GET /projects/{project_id}", "denied", "mallory@example.org") in [
        (e["action"], e["outcome"], e["user"]) for e in everything
    ]
    dump = json.dumps(everything)
    assert alice.cookie.split("=", 1)[1] not in dump and mallory.cookie.split("=", 1)[1] not in dump
    assert TOKEN not in dump and "Customer" not in dump  # no tokens, no data values

    with session_scope(sstate.sessions) as s:
        assert verify_chain(s).ok
    assert admin_cli(["audit-verify", "--home", str(sstate.settings.home)]) == 0
    tamper = sstate.sessions
    owner = None
    if sstate.settings.database_url:
        # ADR-023: the API's own role may only add and read audit events.
        for statement in (
            "UPDATE audit_events SET outcome = 'ok' WHERE outcome = 'denied'",
            "DELETE FROM audit_events WHERE seq = 2",
        ):
            with (
                pytest.raises(ProgrammingError, match="permission denied"),
                session_scope(sstate.sessions) as s,
            ):
                s.execute(text(statement))
        owner = server_storage.owner_engine(sstate.settings)  # an administrator tampering
        tamper = make_session_factory(owner)
    try:
        # ADR-029: the append-only triggers refuse even the table owner...
        with (
            pytest.raises(DBAPIError, match="append-only"),
            session_scope(tamper) as s,
        ):
            s.execute(text("UPDATE audit_events SET outcome = 'ok' WHERE outcome = 'denied'"))
        # ...until a fully privileged operator disables them: then only detection is left.
        with session_scope(tamper) as s:
            disable_audit_triggers(s)
            s.execute(text("UPDATE audit_events SET outcome = 'ok' WHERE outcome = 'denied'"))
        with session_scope(sstate.sessions) as s:
            check = verify_chain(s)
            assert not check.ok and check.first_bad_seq is not None
        assert admin_cli(["audit-verify", "--home", str(sstate.settings.home)]) == 1
        with session_scope(tamper) as s:
            disable_audit_triggers(s)
            s.execute(text("DELETE FROM audit_events WHERE seq = 2"))
        with session_scope(sstate.sessions) as s:
            assert verify_chain(s).first_bad_seq == 3
    finally:
        if owner is not None:
            owner.dispose()


def test_local_mode_is_unchanged(client: TestClient) -> None:
    assert client.get(f"{V1}/auth/config").json() == {"mode": "local"}
    me = client.get(f"{V1}/me").json()
    assert me["mode"] == "local" and me["user"]["name"] == "Local user"
    pid = client.post(f"{V1}/projects", json={"name": "Mine"}).json()["id"]
    assert client.get(f"{V1}/projects/{pid}").json()["role"] == "owner"
    assert client.get(f"{V1}/auth/login", follow_redirects=False).status_code == 404
    assert client.get(f"{V1}/projects/{pid}/members").status_code == 409


def test_https_deployment_uses_the_canonical_origin_and_secure_cookies(
    server_settings: Settings, idp: FakeIdp
) -> None:
    """ADR-021: callbacks use the https public origin; cookies are Secure, HttpOnly, Lax."""
    https = replace(server_settings, public_url="https://axiom.example.org").validated()
    state = AppState.build(https)
    state.oidc_client = OidcClient(https, http=idp.http())
    with TestClient(create_app(https, state), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        res = c.get(f"{V1}/auth/login", follow_redirects=False)
        cookies = res.headers.get_list("set-cookie")
        login_raw = next(x for x in cookies if x.startswith("axiom_login="))
        url = res.headers["location"]
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert q["redirect_uri"] == "https://axiom.example.org/api/axiom/auth/callback"
        for attr in ("Secure", "HttpOnly", "SameSite=lax"):
            assert attr in login_raw, login_raw
        code, st = idp.approve(url, "sub-h", "h@example.org", name="H")
        done = finish(c, code, st, _set_cookies(res)["axiom_login"])
        assert done.status_code == 302
        session_raw = next(
            x for x in done.headers.get_list("set-cookie") if x.startswith("__Host-axiom_session=")
        )
        for attr in ("Secure", "HttpOnly", "SameSite=lax", "Path=/"):
            assert attr in session_raw, session_raw
        assert "domain=" not in session_raw.lower()  # __Host-: host-only
        assert not any(x.startswith("axiom_session=") for x in done.headers.get_list("set-cookie"))


def test_server_mode_settings_are_checked(settings: Settings) -> None:
    base = replace(settings, auth_mode="oidc", oidc_client_id="axiom", **SERVER_KEYS)
    with pytest.raises(ValueError, match="AXIOM_PUBLIC_URL"):
        replace(base, oidc_issuer=ISSUER).validated()
    with pytest.raises(ValueError, match="https"):
        replace(base, public_url="http://axiom.example.org", oidc_issuer=ISSUER).validated()
    with pytest.raises(ValueError, match="https"):
        replace(
            base, public_url="https://axiom.example.org", oidc_issuer="http://idp.example.org"
        ).validated()
    ok = replace(
        base, public_url="https://axiom.example.org", oidc_issuer="https://idp.example.org"
    ).validated()
    assert ok.secure_cookies


@pytest.mark.parametrize(
    ("public_url", "message"),
    [
        ("http://127.0.0.1:3000", "AXIOM_ALLOW_LOOPBACK_HTTP"),  # loopback http needs opt-in
        ("http://localhost", "AXIOM_ALLOW_LOOPBACK_HTTP"),
        ("http://axiom.example.org", "must use https"),
        ("ftp://axiom.example.org", "must use https"),
        ("axiom.example.org", "absolute URL"),
        ("https://", "absolute URL"),
        ("https://user:pw@axiom.example.org", "no credentials"),
        ("https://axiom.example.org/axiom", "origin only"),
        ("https://axiom.example.org?x=1", "query"),
        ("https://axiom.example.org#top", "fragment"),
        ("https://axiom.example.org:99999", "not a valid URL"),
    ],
)
def test_public_url_must_be_an_https_origin(
    settings: Settings, public_url: str, message: str
) -> None:
    """ADR-021: server mode never falls back to http silently."""
    base = replace(
        settings,
        auth_mode="oidc",
        oidc_client_id="axiom",
        oidc_issuer="https://idp.example.org",
        public_url=public_url,
    )
    with pytest.raises(ValueError, match=message):
        base.validated()


def test_loopback_http_needs_the_test_switch(settings: Settings) -> None:
    base = replace(
        settings,
        auth_mode="oidc",
        oidc_client_id="axiom",
        oidc_issuer="http://127.0.0.1:8180/realms/x",
        public_url="http://127.0.0.1:3000",
        **SERVER_KEYS,
    )
    with pytest.raises(ValueError, match="AXIOM_ALLOW_LOOPBACK_HTTP"):
        base.validated()
    ok = replace(base, allow_loopback_http=True).validated()
    assert not ok.secure_cookies  # honest: no Secure cookies over plain http
    # The switch never makes a non-loopback http address acceptable.
    with pytest.raises(ValueError, match="must use https"):
        replace(ok, public_url="http://axiom.example.org").validated()


def test_from_env_reads_the_loopback_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXIOM_ALLOW_LOOPBACK_HTTP", "1")
    assert Settings.from_env().allow_loopback_http
    monkeypatch.setenv("AXIOM_ALLOW_LOOPBACK_HTTP", "yes")  # only the exact value "1"
    assert not Settings.from_env().allow_loopback_http


def test_metrics_token_must_differ_from_the_service_token(settings: Settings) -> None:
    assert settings.service_token == TOKEN
    with pytest.raises(ValueError, match="differ from the service token"):
        AppState.build(replace(settings, metrics_token=TOKEN).validated())


def test_api_server_ignores_forwarded_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-021: uvicorn must not rewrite the client or scheme from X-Forwarded-*."""
    import uvicorn

    from axiom_api import main

    seen: dict[str, object] = {}
    monkeypatch.setattr(main, "create_app", lambda _settings: object())
    monkeypatch.setattr(main.observability, "configure_logging", lambda *_a: None)
    monkeypatch.setattr(uvicorn, "run", lambda _app, **kw: seen.update(kw))
    monkeypatch.setenv("AXIOM_API_HOST", "127.0.0.1")
    main.run()
    assert seen["proxy_headers"] is False
    assert seen["forwarded_allow_ips"] == ""
    assert seen["host"] == "127.0.0.1"


def test_decide_refuses_unclassified_routes(sstate: AppState) -> None:
    with session_scope(sstate.sessions) as s:
        with pytest.raises(ApiError) as exc:
            decide(s, sstate.settings, None, "GET /mystery", {})
        assert exc.value.status == 401
        from axiom_api.auth.access import Principal

        p = Principal("u", None, None, False)
        with pytest.raises(ApiError) as exc:
            decide(s, sstate.settings, p, "GET /mystery", {})
        assert exc.value.code == "route_not_classified"

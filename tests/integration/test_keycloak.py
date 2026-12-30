"""P8.1 against a real OpenID provider: Keycloak from deploy/test/compose.yaml.

Runs only when the test services are up (``AXIOM_TEST_SERVICES=1``); the Linux CI job
``server-services`` starts them and sets the variable, so these tests run on every push.
Users and secrets are the fixed test values from deploy/test/keycloak/axiom-test-realm.json.
"""

from __future__ import annotations

import html
import os
import re
from collections.abc import Iterator
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from axiom_api.main import create_app
from axiom_api.settings import Settings
from axiom_api.state import AppState
from tests.conftest import TOKEN

pytestmark = [
    pytest.mark.services,
    pytest.mark.skipif(
        os.environ.get("AXIOM_TEST_SERVICES") != "1",
        reason="needs deploy/test/compose.yaml running and AXIOM_TEST_SERVICES=1",
    ),
]

V1 = "/api/v1"
KEYCLOAK = os.environ.get("AXIOM_TEST_KEYCLOAK_URL", "http://127.0.0.1:8180")
ISSUER = f"{KEYCLOAK}/realms/axiom-test"
PASSWORD = "test-only-password"


@pytest.fixture
def kc_client(settings: Settings) -> Iterator[TestClient]:
    server = replace(
        settings,
        auth_mode="oidc",
        public_url="http://127.0.0.1:3000",
        allow_loopback_http=True,
        oidc_issuer=ISSUER,
        oidc_client_id="axiom",
        oidc_client_secret="test-only-client-secret",
        oidc_allowed_domains=("example.org",),
        admin_emails=("ada@example.org",),
    ).validated()
    state = AppState.build(server)
    with TestClient(create_app(server, state), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c


def _login_at_keycloak(authorize_url: str, username: str, password: str) -> tuple[str, str]:
    """Fill in Keycloak's login form like a browser; return (code, state) from the redirect."""
    with httpx.Client(follow_redirects=False, timeout=20) as browser:
        page = browser.get(authorize_url)
        assert page.status_code == 200, page.text[:500]
        action = re.search(r'id="kc-form-login"[^>]*action="([^"]+)"', page.text) or re.search(
            r'action="([^"]+login-actions/authenticate[^"]*)"', page.text
        )
        assert action, "Keycloak login form not found"
        # Keycloak marks its cookies Secure; browsers treat loopback as a secure context and
        # send them over http, httpx does not, so send them as a browser would.
        jar = "; ".join(f"{c.name}={c.value}" for c in browser.cookies.jar)
        res = browser.post(
            html.unescape(action.group(1)),
            data={"username": username, "password": password, "credentialId": ""},
            headers={"cookie": jar},
        )
        assert res.status_code == 302, res.text[:500]
        location = res.headers["location"]
    assert location.startswith("http://127.0.0.1:3000/api/axiom/auth/callback?"), location
    q = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
    return q["code"], q["state"]


def _sign_in(client: TestClient, username: str, password: str = PASSWORD) -> httpx.Response:
    start = client.get(f"{V1}/auth/login", follow_redirects=False)
    assert start.status_code == 302
    assert start.headers["location"].startswith(f"{ISSUER}/protocol/openid-connect/auth?")
    login = start.cookies.get("axiom_login") or re.search(
        r"axiom_login=([^;]+)", start.headers["set-cookie"]
    ).group(1)  # type: ignore[union-attr]
    code, state = _login_at_keycloak(start.headers["location"], username, password)
    return client.get(
        f"{V1}/auth/callback",
        params={"code": code, "state": state},
        headers={"cookie": f"axiom_login={login}"},
        follow_redirects=False,
    )


def _session(res: httpx.Response) -> str:
    match = re.search(r"axiom_session=([^;]+)", ",".join(res.headers.get_list("set-cookie")))
    assert match, res.headers
    return f"axiom_session={match.group(1)}"


def test_real_provider_sign_in_roles_and_sign_out(kc_client: TestClient) -> None:
    ada = _session(res := _sign_in(kc_client, "ada"))
    assert res.headers["location"] == "/projects"
    me = kc_client.get(f"{V1}/me", headers={"cookie": ada}).json()
    assert me["user"]["email"] == "ada@example.org" and me["user"]["is_admin"] is True
    assert me["user"]["name"] == "Ada Test"

    grace = _session(_sign_in(kc_client, "grace"))
    pid = kc_client.post(f"{V1}/projects", json={"name": "KC"}, headers={"cookie": ada}).json()[
        "id"
    ]
    assert kc_client.get(f"{V1}/projects/{pid}", headers={"cookie": grace}).status_code == 404
    kc_client.post(
        f"{V1}/projects/{pid}/members",
        json={"email": "grace@example.org", "role": "viewer"},
        headers={"cookie": ada},
    )
    assert (
        kc_client.get(f"{V1}/projects/{pid}", headers={"cookie": grace}).json()["role"] == "viewer"
    )

    out = kc_client.post(f"{V1}/auth/logout", headers={"cookie": grace})
    assert out.status_code == 200
    assert kc_client.get(f"{V1}/me", headers={"cookie": grace}).status_code == 401


def test_real_provider_refusals(kc_client: TestClient) -> None:
    # Wrong password: Keycloak shows the form again and never redirects back.
    start = kc_client.get(f"{V1}/auth/login", follow_redirects=False)
    with pytest.raises(AssertionError):
        _login_at_keycloak(start.headers["location"], "ada", "wrong")
    # An address the provider has not verified is refused by the allowed-domains rule.
    res = _sign_in(kc_client, "unverified")
    assert res.headers["location"] == "/sign-in?error=not_allowed"
    # A code can be exchanged once: replaying the callback fails.
    start = kc_client.get(f"{V1}/auth/login", follow_redirects=False)
    login = re.search(r"axiom_login=([^;]+)", start.headers["set-cookie"]).group(1)  # type: ignore[union-attr]
    code, state = _login_at_keycloak(start.headers["location"], "grace", PASSWORD)
    first = kc_client.get(
        f"{V1}/auth/callback",
        params={"code": code, "state": state},
        headers={"cookie": f"axiom_login={login}"},
        follow_redirects=False,
    )
    assert first.headers["location"] == "/projects"
    again = kc_client.get(
        f"{V1}/auth/callback",
        params={"code": code, "state": state},
        headers={"cookie": f"axiom_login={login}"},
        follow_redirects=False,
    )
    assert again.headers["location"].startswith("/sign-in?error=")

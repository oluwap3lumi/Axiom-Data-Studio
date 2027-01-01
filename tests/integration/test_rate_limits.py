"""ADR-019: rate limits and sign-in lock-out through the real API in server mode."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from axiom_api.auth.oidc import OidcClient
from axiom_api.main import create_app
from axiom_api.persistence.models import AuditEvent
from axiom_api.settings import Settings
from axiom_api.state import AppState
from tests.conftest import TOKEN
from tests.fake_oidc import FakeIdp
from tests.integration.test_server_mode import (  # noqa: F401 - pytest fixtures
    V1,
    finish,
    idp,
    server_settings,
    sign_in,
    start,
)

CLIENT = "x-axiom-client-ip"


def _client(settings: Settings, provider: FakeIdp, **limits: int) -> Iterator[TestClient]:
    s = replace(settings, **limits).validated()
    state = AppState.build(s)
    state.oidc_client = OidcClient(s, http=provider.http())
    with TestClient(create_app(s, state), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c


@pytest.fixture
def limited(server_settings: Settings, idp: FakeIdp) -> Iterator[TestClient]:  # noqa: F811
    yield from _client(
        server_settings,
        idp,
        rate_limit_writes_per_minute=3,
        rate_limit_reads_per_minute=5,
        rate_limit_signin_per_minute=10,
        signin_lockout_failures=3,
    )


def test_each_user_has_a_write_and_a_read_budget(limited: TestClient, idp: FakeIdp) -> None:  # noqa: F811
    alice = sign_in(limited, idp, "alice")
    bob = sign_in(limited, idp, "bob")
    for i in range(3):
        assert alice.post(f"{V1}/projects", json={"name": f"P{i}"}).status_code == 201
    refused = alice.post(f"{V1}/projects", json={"name": "P3"})
    assert refused.status_code == 429 and refused.json()["code"] == "rate_limited"
    assert 1 <= int(refused.headers["Retry-After"]) <= 60
    assert alice.get(f"{V1}/projects").status_code == 200  # reads have their own budget
    assert bob.post(f"{V1}/projects", json={"name": "Bob's"}).status_code == 201
    for _ in range(4):
        alice.get(f"{V1}/me")
    assert alice.get(f"{V1}/me").status_code == 429


def test_signin_is_limited_per_client_address(limited: TestClient) -> None:
    for _ in range(10):
        res = limited.get(
            f"{V1}/auth/login", headers={CLIENT: "203.0.113.7"}, follow_redirects=False
        )
        assert res.status_code == 302
    res = limited.get(f"{V1}/auth/login", headers={CLIENT: "203.0.113.7"}, follow_redirects=False)
    assert res.status_code == 429 and res.json()["code"] == "rate_limited"
    other = limited.get(
        f"{V1}/auth/login", headers={CLIENT: "198.51.100.9"}, follow_redirects=False
    )
    assert other.status_code == 302


def test_failed_signins_lock_the_address_out(limited: TestClient, idp: FakeIdp) -> None:  # noqa: F811
    attacker = {CLIENT: "203.0.113.66"}
    for _ in range(3):  # forged callbacks: unknown state
        res = limited.get(
            f"{V1}/auth/callback",
            params={"code": "x", "state": "forged"},
            headers=attacker,
            follow_redirects=False,
        )
        assert res.status_code == 302 and "error=" in res.headers["location"]
    locked = limited.get(f"{V1}/auth/login", headers=attacker, follow_redirects=False)
    assert locked.status_code == 429 and locked.json()["code"] == "locked_out"
    assert int(locked.headers["Retry-After"]) > 800
    limited.get(f"{V1}/auth/login", headers=attacker, follow_redirects=False)  # refused again
    # ADR-029: the start of the lock-out is audited once, with the address pseudonymised.
    with limited.app.state.axiom.sessions() as s:  # type: ignore[attr-defined]
        events = s.scalars(select(AuditEvent).where(AuditEvent.action == "sign_in_lockout")).all()
    assert len(events) == 1 and events[0].outcome == "denied" and events[0].status == 429
    assert events[0].target["client"].startswith("addr-")
    assert "203.0.113.66" not in json.dumps(events[0].target)
    # Somebody else signs in normally.
    url, login = start(limited)
    code, st = idp.approve(url, sub="sub-carol", email="carol@example.org")
    assert finish(limited, code, st, login).headers["location"] == "/projects"


def test_cancelling_at_the_provider_is_not_a_failure(limited: TestClient) -> None:
    for _ in range(5):
        limited.get(
            f"{V1}/auth/callback",
            params={"error": "access_denied"},
            headers={CLIENT: "203.0.113.5"},
            follow_redirects=False,
        )
    res = limited.get(f"{V1}/auth/login", headers={CLIENT: "203.0.113.5"}, follow_redirects=False)
    assert res.status_code == 302


def test_local_mode_has_no_limits_by_default(client: TestClient) -> None:
    for i in range(150):
        assert client.post(f"{V1}/projects", json={"name": f"L{i}"}).status_code == 201


def test_limits_can_be_switched_on_in_local_mode_but_need_a_user(settings: Settings) -> None:
    """Local mode has no users to key on, so only the sign-in routes would apply."""
    state = AppState.build(replace(settings, rate_limit="on"))
    assert state.rate_limiter is not None


@pytest.mark.parametrize(
    ("field", "value"),
    [("rate_limit_writes_per_minute", 0), ("signin_lockout_failures", -1), ("rate_limit", "maybe")],
)
def test_bad_settings_are_refused(settings: Settings, field: str, value: object) -> None:
    with pytest.raises(ValueError):
        replace(settings, **{field: value}).validated()

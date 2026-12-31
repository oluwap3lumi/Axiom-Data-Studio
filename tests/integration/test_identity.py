"""ADR-022: accounts, administrators, sessions and sign-out in server mode.

Uses the fake provider from ``tests.fake_oidc`` (real RSA signatures and PKCE checks). The
live provider tests are in ``test_keycloak.py``.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select

from axiom_api import admin, admin_accounts
from axiom_api.auth.oidc import OidcClient
from axiom_api.main import create_app
from axiom_api.persistence.db import session_scope
from axiom_api.persistence.models import (
    AdminGrant,
    AuditEvent,
    Project,
    ProjectMember,
    User,
    UserSession,
)
from axiom_api.settings import Settings
from axiom_api.state import AppState
from tests import server_storage
from tests.conftest import SERVER_KEYS, TOKEN
from tests.fake_oidc import CLIENT_ID, ISSUER, FakeIdp
from tests.integration.test_server_mode import As, _set_cookies, start

V1 = "/api/v1"


@pytest.fixture
def idp() -> FakeIdp:
    return FakeIdp()


@pytest.fixture
def base(settings: Settings) -> Settings:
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


class Env:
    """A server-mode app on a fake provider; ``settings`` can be changed between requests."""

    def __init__(self, settings: Settings, idp: FakeIdp) -> None:
        self.idp = idp
        self.state = AppState.build(settings)
        self.state.oidc_client = OidcClient(settings, http=idp.http())
        self.client = TestClient(
            create_app(settings, self.state), headers={"Authorization": f"Bearer {TOKEN}"}
        )

    def reconfigure(self, **changes: Any) -> None:
        self.state.settings = replace(self.state.settings, **changes)
        self.state.oidc_client = OidcClient(self.state.settings, http=self.idp.http())

    def sign_in(
        self,
        sub: str,
        email: str | None,
        *,
        verified: bool = True,
        cookie: str | None = None,
    ) -> Any:
        url, login = start(self.client)
        code, st = self.idp.approve(url, sub, email, verified=verified)
        headers = {"cookie": f"axiom_login={login}" + (f"; {cookie}" if cookie else "")}
        return self.client.get(
            f"{V1}/auth/callback",
            params={"code": code, "state": st},
            headers=headers,
            follow_redirects=False,
        )

    def user(self, sub: str, email: str | None = None, **kw: Any) -> As:
        res = self.sign_in(sub, email or f"{sub}@example.org", **kw)
        assert res.status_code == 302 and res.headers["location"] == "/projects", res.headers
        return As(self.client, f"axiom_session={_set_cookies(res)['axiom_session']}")

    def events(self, action: str) -> list[AuditEvent]:
        with session_scope(self.state.sessions, write=False) as s:
            return list(
                s.scalars(
                    select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.seq)
                )
            )

    def user_id(self, sub: str) -> str:
        with session_scope(self.state.sessions, write=False) as s:
            return s.scalars(select(User.id).where(User.subject == sub)).one()

    def cli(self, cmd: str, **kw: str) -> tuple[int, Any]:
        args = argparse.Namespace(**kw)
        code = admin_accounts.run(self.state.settings, cmd, args)
        return code, None


@pytest.fixture
def env(base: Settings, idp: FakeIdp) -> Iterator[Env]:
    e = Env(base, idp)
    with e.client:
        yield e


def _me(who: As) -> dict[str, Any]:
    res = who.get(f"{V1}/me")
    assert res.status_code == 200, res.text
    return res.json()["user"]


# --- administrators ------------------------------------------------------------------------


def test_admin_rights_are_bound_to_the_first_verified_identity(env: Env) -> None:
    first = env.user("sub-admin-1", "admin@example.org")
    assert _me(first)["is_admin"] is True
    # Another subject with the same verified address (address reassigned, second provider
    # account): signs in as a separate account, never linked, never an administrator.
    second = env.user("sub-admin-2", "admin@example.org")
    assert _me(second)["is_admin"] is False
    assert _me(second)["id"] != _me(first)["id"]
    refused = env.events("admin_grant")[-1]
    assert refused.outcome == "denied"
    assert refused.target == {"by": "sign_in", "reason": "address_held_by_another_account"}
    assert second.get(f"{V1}/admin/users").status_code == 403


def test_unverified_or_unlisted_addresses_never_become_administrators(env: Env) -> None:
    fake = env.user("sub-fake", "admin@example.org", verified=False)
    assert _me(fake)["is_admin"] is False
    with session_scope(env.state.sessions, write=False) as s:
        assert s.scalars(select(AdminGrant)).first() is None
    # An unverified copy of the address establishes nothing, so it does not block the owner.
    real = env.user("sub-real", "admin@example.org")
    assert _me(real)["is_admin"] is True
    assert env.cli("admin-grant", user_id=env.user_id("sub-fake"))[0] == 2  # unverified


def test_an_address_shared_by_verified_accounts_needs_the_operator(env: Env) -> None:
    env.reconfigure(admin_emails=())
    env.user("sub-one", "ops@example.org")
    env.user("sub-two", "ops@example.org")
    env.reconfigure(admin_emails=("ops@example.org",))  # listed after both accounts existed
    one = env.user("sub-one", "ops@example.org")
    assert _me(one)["is_admin"] is False
    assert env.events("admin_grant")[-1].target["reason"] == "address_shared_by_accounts"
    assert env.cli("admin-grant", user_id=env.user_id("sub-one"))[0] == 0  # the operator decides
    assert _me(one)["is_admin"] is True
    two = env.user("sub-two", "ops@example.org")
    assert _me(two)["is_admin"] is False
    assert env.cli("admin-grant", user_id=env.user_id("sub-two"))[0] == 2  # held by sub-one


def test_removing_an_address_from_the_list_takes_effect_at_once(env: Env) -> None:
    root = env.user("sub-root", "admin@example.org")
    assert _me(root)["is_admin"] is True
    env.reconfigure(admin_emails=())
    assert _me(root)["is_admin"] is False
    assert root.get(f"{V1}/admin/audit").status_code == 403
    env.reconfigure(admin_emails=("admin@example.org",))
    assert _me(root)["is_admin"] is True  # the grant is still bound to this account


def test_cli_provisioning_grants_only_through_the_command(env: Env) -> None:
    env.reconfigure(admin_provisioning="cli")
    root = env.user("sub-root", "admin@example.org")
    assert _me(root)["is_admin"] is False
    assert env.events("admin_grant") == []
    uid = env.user_id("sub-root")
    assert env.cli("admin-grant", user_id=uid)[0] == 0
    assert _me(root)["is_admin"] is True
    assert env.cli("admin-revoke", user_id=uid)[0] == 0
    assert _me(root)["is_admin"] is False
    # A revoked grant is not restored by signing in again, even in sign_in mode.
    env.reconfigure(admin_provisioning="sign_in")
    again = env.user("sub-root", "admin@example.org")
    assert _me(again)["is_admin"] is False
    assert env.events("admin_grant")[-1].target["reason"] == "revoked"
    actions = [e.action for e in env.events("admin admin-grant") + env.events("admin admin-revoke")]
    assert actions == ["admin admin-grant", "admin admin-revoke"]


def test_existing_accounts_get_no_rights_from_the_migration(env: Env) -> None:
    """A deployment from before ADR-022: a listed, verified account with no grant."""
    with session_scope(env.state.sessions) as s:
        s.add(
            User(
                issuer=ISSUER,
                subject="sub-old",
                email="admin@example.org",
                email_verified=True,
                name="Old",
            )
        )
    with session_scope(env.state.sessions, write=False) as s:
        assert s.scalars(select(AdminGrant)).first() is None
    old = env.user("sub-old", "admin@example.org")  # its next sign-in creates the grant
    assert _me(old)["is_admin"] is True


def test_users_cannot_raise_their_own_roles(env: Env) -> None:
    owner, editor = env.user("sub-o"), env.user("sub-e")
    pid = owner.post(f"{V1}/projects", json={"name": "P"}).json()["id"]
    owner.post(
        f"{V1}/projects/{pid}/members", json={"email": "sub-e@example.org", "role": "editor"}
    )
    res = editor.post(
        f"{V1}/projects/{pid}/members", json={"email": "sub-e@example.org", "role": "owner"}
    )
    assert res.status_code == 403
    assert editor.get(f"{V1}/projects/{pid}").json()["role"] == "editor"
    # Being an administrator gives no access to project data either.
    root = env.user("sub-root", "admin@example.org")
    assert _me(root)["is_admin"] is True
    assert root.get(f"{V1}/projects/{pid}").status_code == 404


def test_shared_addresses_are_never_resolved_by_guessing(env: Env) -> None:
    owner = env.user("sub-o")
    env.user("sub-x1", "shared@example.org")
    env.user("sub-x2", "shared@example.org")
    pid = owner.post(f"{V1}/projects", json={"name": "P"}).json()["id"]
    res = owner.post(
        f"{V1}/projects/{pid}/members", json={"email": "shared@example.org", "role": "viewer"}
    )
    assert res.status_code == 409 and res.json()["code"] == "ambiguous_user"
    assert env.cli("user-disable", user_id=env.user_id("sub-x2"))[0] == 0
    ok = owner.post(
        f"{V1}/projects/{pid}/members", json={"email": "shared@example.org", "role": "viewer"}
    )
    assert ok.status_code == 200
    assert {m["user_id"] for m in ok.json()} >= {env.user_id("sub-x1")}


# --- domains, sessions, disabled accounts ---------------------------------------------------


def test_removing_a_domain_signs_its_users_out(env: Env) -> None:
    env.reconfigure(oidc_allowed_domains=("example.org", "partner.org"))
    bob = env.user("sub-bob", "bob@partner.org")
    assert bob.get(f"{V1}/me").status_code == 200
    env.reconfigure(oidc_allowed_domains=("example.org",))
    assert bob.get(f"{V1}/me").status_code == 401
    assert "error=not_allowed" in env.sign_in("sub-bob", "bob@partner.org").headers["location"]
    # Look-alike domains are not subdomains, and subdomains are not the domain.
    for email in ("eve@example.org.evil", "eve@evil-example.org", "eve@sub.example.org"):
        assert "error=not_allowed" in env.sign_in("sub-eve", email).headers["location"], email


def test_signing_in_ends_the_browsers_previous_session(env: Env) -> None:
    """Session fixation: a session cookie planted in or left in the browser is ended."""
    planted = env.user("sub-attacker")
    cookie = planted.cookie
    res = env.sign_in("sub-victim", "victim@example.org", cookie=cookie)
    assert res.status_code == 302
    new = _set_cookies(res)["axiom_session"]
    assert f"axiom_session={new}" != cookie
    assert planted.get(f"{V1}/me").status_code == 401
    assert As(env.client, f"axiom_session={new}").get(f"{V1}/me").json()["user"]["email"] == (
        "victim@example.org"
    )


def test_disable_enable_and_revoke_with_the_cli(env: Env) -> None:
    alice = env.user("sub-alice")
    phone = env.user("sub-alice")  # a second device
    uid = env.user_id("sub-alice")
    assert env.cli("sessions-revoke", user_id=uid)[0] == 0
    assert alice.get(f"{V1}/me").status_code == 401 and phone.get(f"{V1}/me").status_code == 401
    alice = env.user("sub-alice")
    assert env.cli("user-disable", user_id=uid)[0] == 0
    assert alice.get(f"{V1}/me").status_code == 401
    assert "error=disabled" in env.sign_in("sub-alice", "sub-alice@example.org").headers["location"]
    assert env.cli("user-enable", user_id=uid)[0] == 0
    assert env.user("sub-alice").get(f"{V1}/me").status_code == 200
    assert env.cli("user-disable", user_id="no-such-user")[0] == 2
    targets = [e.target for e in env.events("admin user-disable")]
    assert targets and targets[0]["user"] == uid and targets[0]["sessions"] == "1"


def test_ownerless_projects_get_an_owner_only_through_the_cli(env: Env) -> None:
    """Projects made in local mode have no members: invisible to everyone in server mode."""
    with session_scope(env.state.sessions) as s:
        project = Project(name="From local mode", name_key="from local mode")
        s.add(project)
        s.flush()
        pid = project.id
    alice, root = env.user("sub-alice"), env.user("sub-root", "admin@example.org")
    assert _me(root)["is_admin"] is True
    for who in (alice, root):
        assert who.get(f"{V1}/projects/{pid}").status_code == 404
        assert who.get(f"{V1}/projects").json()["total"] == 0
    assert env.cli("project-owner", project_id=pid, user_id=env.user_id("sub-alice"))[0] == 0
    assert alice.get(f"{V1}/projects/{pid}").json()["role"] == "owner"
    # Not a back door into projects that already have an owner.
    assert env.cli("project-owner", project_id=pid, user_id=env.user_id("sub-root"))[0] == 2
    assert root.get(f"{V1}/projects/{pid}").status_code == 404
    with session_scope(env.state.sessions, write=False) as s:
        assert s.scalar(select(ProjectMember).where(ProjectMember.project_id == pid)) is not None


def test_cli_lists_accounts_and_grants(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The PostgreSQL test run: the CLI reads the database settings from the environment.
    for name, value in server_storage.env_for(env.state.settings).items():
        monkeypatch.setenv(name, value)
    env.user("sub-root", "admin@example.org")
    env.user("sub-alice")
    home = str(env.state.settings.home)
    capsys.readouterr()
    assert admin.main(["users", "--home", home]) == 0
    users = json.loads(capsys.readouterr().out)
    assert {u["email"] for u in users} == {"admin@example.org", "sub-alice@example.org"}
    assert all(u["live_sessions"] == 1 for u in users)
    # Through the real CLI the address list comes from the environment: here it is unset,
    # so the grant exists but is not in effect.
    assert admin.main(["admins", "--home", home]) == 0
    grants = json.loads(capsys.readouterr().out)
    assert [g["email"] for g in grants] == ["admin@example.org"]
    assert grants[0]["effective"] is False and grants[0]["granted_by"] == "sign_in"


# --- sign-out ---------------------------------------------------------------------------


def test_sign_out_ends_the_session_and_offers_the_providers_page(env: Env) -> None:
    alice = env.user("sub-alice")
    out = alice.post(f"{V1}/auth/logout").json()
    assert out["signed_out"] is True and out["sessions_ended"] == 1
    url = urlsplit(out["provider_logout_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/logout"
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert q == {
        "client_id": CLIENT_ID,
        "post_logout_redirect_uri": "http://127.0.0.1:3000/sign-in?signed_out=1",
    }
    assert alice.get(f"{V1}/me").status_code == 401
    # Signing out again: nothing to end, no provider page, still a success.
    again = alice.post(f"{V1}/auth/logout").json()
    assert again == {"signed_out": True, "sessions_ended": 0, "provider_logout_url": None}
    event = env.events("sign_out")[-1]
    assert event.target == {"scope": "this_browser", "sessions": "1", "provider_logout": "yes"}


def test_sign_out_everywhere(env: Env) -> None:
    laptop, phone, other = env.user("sub-a"), env.user("sub-a"), env.user("sub-b")
    out = laptop.post(f"{V1}/auth/logout", json={"everywhere": True}).json()
    assert out["sessions_ended"] == 2
    assert phone.get(f"{V1}/me").status_code == 401
    assert other.get(f"{V1}/me").status_code == 200


def test_provider_logout_can_be_off_or_absent(env: Env) -> None:
    env.reconfigure(oidc_provider_logout="off")
    assert env.user("sub-a").post(f"{V1}/auth/logout").json()["provider_logout_url"] is None
    env.reconfigure(oidc_provider_logout="auto")
    env.idp.tamper["metadata"] = {}
    assert env.user("sub-b").post(f"{V1}/auth/logout").json()["provider_logout_url"] is None
    # An end_session_endpoint that is not https is ignored rather than followed.
    env.reconfigure(allow_loopback_http=True)
    env.idp.tamper["metadata"] = {"end_session_endpoint": "http://evil.example/logout"}
    env.state.oidc_client = OidcClient(env.state.settings, http=env.idp.http())
    assert env.user("sub-c").post(f"{V1}/auth/logout").json()["provider_logout_url"] is None


# --- tokens ----------------------------------------------------------------------------


def _fails(env: Env, sub: str = "sub-mallory") -> None:
    res = env.sign_in(sub, f"{sub}@example.org")
    assert res.headers["location"].startswith("/sign-in?error="), res.headers
    with session_scope(env.state.sessions, write=False) as s:
        assert s.scalars(select(UserSession)).first() is None


def test_tokens_issued_long_ago_or_in_the_future_are_refused(env: Env) -> None:
    now = int(time.time())
    env.idp.tamper["claims"] = {"iat": now - 3600, "exp": now + 300}
    _fails(env)
    env.idp.tamper["claims"] = {"iat": now + 3600, "exp": now + 7200}
    _fails(env)


def test_a_token_without_kid_needs_an_unambiguous_key(env: Env, idp: FakeIdp) -> None:
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    two = idp.jwks()["keys"] + [
        json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(other.public_key())) | {"kid": "k2"}
    ]
    original = idp.jwks
    idp.jwks = lambda: {"keys": two}  # type: ignore[method-assign]

    def no_kid(claims: dict[str, Any], **_: Any) -> str:
        return jwt.encode(claims, idp.key, algorithm="RS256")

    idp.id_token = no_kid  # type: ignore[method-assign]
    _fails(env)
    idp.jwks = original  # type: ignore[method-assign]
    env.state.oidc_client = OidcClient(env.state.settings, http=idp.http())
    assert env.sign_in("sub-ok", "ok@example.org").headers["location"] == "/projects"


@pytest.mark.parametrize("case", ["empty_sub", "long_sub", "no_nonce", "not_json", "no_id_token"])
def test_malformed_provider_answers_are_refused(env: Env, idp: FakeIdp, case: str) -> None:
    if case == "empty_sub":
        idp.tamper["claims"] = {"sub": ""}
    elif case == "long_sub":
        idp.tamper["claims"] = {"sub": "x" * 300}
    elif case == "no_nonce":
        idp.tamper["claims"] = {"nonce": None}
    else:
        handler = idp.handler

        def broken(request: Any) -> Any:
            import httpx

            if request.url.path.endswith("/token"):
                if case == "not_json":
                    return httpx.Response(200, content=b"<html>")
                return httpx.Response(200, json={"access_token": "x"})
            return handler(request)

        idp.handler = broken  # type: ignore[method-assign]
        env.state.oidc_client = OidcClient(env.state.settings, http=idp.http())
    _fails(env)


def test_provider_endpoints_must_be_https(base: Settings, idp: FakeIdp) -> None:
    """Loopback http works only with the test switch; any other http endpoint is refused."""
    settings = replace(base, oidc_issuer="https://idp.example.org/realms/x")
    https_idp = FakeIdp(issuer="https://idp.example.org/realms/x")
    https_idp.tamper["metadata"] = {"token_endpoint": "http://idp.example.org/realms/x/token"}
    client = OidcClient(settings, http=https_idp.http())
    from axiom_api.errors import ApiError

    with pytest.raises(ApiError) as exc:
        client.metadata()
    assert exc.value.code == "sign_in_unavailable"
    https_idp.tamper["metadata"] = {}
    assert OidcClient(settings, http=https_idp.http()).metadata()["issuer"] == settings.oidc_issuer
    loopback = replace(base, allow_loopback_http=False)
    with pytest.raises(ApiError):
        OidcClient(loopback, http=idp.http()).metadata()


# --- audit -------------------------------------------------------------------------------


def test_authentication_events_hold_no_tokens_or_claims(env: Env) -> None:
    alice = env.user("sub-alice", "alice@example.org")
    alice.post(f"{V1}/auth/logout")
    env.sign_in("sub-eve", "eve@other.org")  # allowed: no domain list
    env.reconfigure(oidc_allowed_domains=("example.org",))
    env.sign_in("sub-eve", "eve@other.org")
    with session_scope(env.state.sessions, write=False) as s:
        events = s.scalars(select(AuditEvent).order_by(AuditEvent.seq)).all()
        tokens = [t for (t,) in s.execute(select(UserSession.token_hash))]
    actions = [e.action for e in events]
    assert {"account_created", "sign_in", "sign_out"} <= set(actions)
    blob = json.dumps([[e.action, e.target, e.outcome] for e in events])
    for secret in ("alice@example.org", "eve@other.org", "sub-alice", "sub-eve", *tokens):
        assert secret not in blob
    created = [e for e in events if e.action == "account_created"]
    assert created[0].target == {"email_verified": "true"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"admin_provisioning": "email"}, "AXIOM_ADMIN_PROVISIONING"),
        ({"oidc_provider_logout": "on"}, "AXIOM_OIDC_PROVIDER_LOGOUT"),
        ({"admin_emails": ("admins",)}, "full e-mail addresses"),
        ({"admin_emails": ("a@b@c.org",)}, "full e-mail addresses"),
        ({"oidc_allowed_domains": ("@example.org",)}, "domain names"),
        ({"oidc_allowed_domains": (".example.org",)}, "domain names"),
        ({"oidc_allowed_domains": ("localhost",)}, "domain names"),
    ],
)
def test_identity_settings_are_checked(
    base: Settings, change: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        replace(base, **change).validated()


def test_identity_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXIOM_ADMIN_PROVISIONING", "cli")
    monkeypatch.setenv("AXIOM_OIDC_PROVIDER_LOGOUT", "off")
    s = Settings.from_env()
    assert (s.admin_provisioning, s.oidc_provider_logout) == ("cli", "off")

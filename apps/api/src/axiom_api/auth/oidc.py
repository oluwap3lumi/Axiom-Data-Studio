"""OpenID Connect sign-in: authorization code flow with PKCE (RFC 7636) and ID token checks.

Every request to the provider goes through one ``httpx.Client``, which tests replace with a
fake provider. Checks on the ID token (OpenID Connect Core 1.0, section 3.1.3.7): signature
with a key from the provider's JWKS and an asymmetric algorithm only; issuer; audience and
authorized party; expiry, issued-at and not-before with 60 s leeway; the nonce of this
sign-in attempt. ADR-022 adds: provider endpoints must be https (http only for loopback with
AXIOM_ALLOW_LOOPBACK_HTTP=1); a token without ``kid`` is accepted only when the provider
publishes a single signing key; tokens issued more than 10 minutes ago (a sign-in attempt's
lifetime) or in the future are refused; subject and e-mail lengths are bounded.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from axiom_api.errors import ApiError
from axiom_api.settings import LOOPBACK_HOSTS, Settings

ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"]
LEEWAY_S = 60
METADATA_TTL_S = 3600
MAX_TOKEN_AGE_S = 600  # the lifetime of a sign-in attempt (routes.auth.LOGIN_TTL)
MAX_SUBJECT = 255
MAX_EMAIL = 320


def random_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class Identity:
    issuer: str
    subject: str
    email: str | None
    email_verified: bool
    name: str | None


def _unavailable() -> ApiError:
    return ApiError(502, "sign_in_unavailable", "The sign-in provider could not be reached.")


def _rejected() -> ApiError:
    # One message for every token problem: details go to the log, not to the browser.
    return ApiError(401, "sign_in_failed", "Sign-in failed. Please try again.")


class OidcClient:
    def __init__(self, settings: Settings, http: httpx.Client | None = None) -> None:
        self.settings = settings
        self.http = http or httpx.Client(timeout=10.0, follow_redirects=False)
        self._lock = threading.Lock()
        self._metadata: dict[str, Any] | None = None
        self._metadata_at = 0.0
        self._keys: jwt.PyJWKSet | None = None

    @property
    def redirect_uri(self) -> str:
        return f"{self.settings.public_url}/api/axiom/auth/callback"

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            res = self.http.get(url, headers={"accept": "application/json"})
        except httpx.HTTPError as exc:
            raise _unavailable() from exc
        if res.status_code != 200:
            raise _unavailable()
        try:
            data = res.json()
        except ValueError as exc:
            raise _unavailable() from exc
        if not isinstance(data, dict):
            raise _unavailable()
        return data

    def _endpoint_ok(self, url: object) -> bool:
        """Provider endpoints: https, or http on loopback only with the test switch."""
        if not isinstance(url, str):
            return False
        parts = urlsplit(url)
        if not parts.hostname or parts.username or parts.password:
            return False
        if parts.scheme == "https":
            return True
        return (
            parts.scheme == "http"
            and parts.hostname in LOOPBACK_HOSTS
            and self.settings.allow_loopback_http
        )

    def metadata(self) -> dict[str, Any]:
        with self._lock:
            if self._metadata and time.monotonic() - self._metadata_at < METADATA_TTL_S:
                return self._metadata
        issuer = self.settings.oidc_issuer
        data = self._get_json(f"{issuer}/.well-known/openid-configuration")
        if str(data.get("issuer", "")).rstrip("/") != issuer:
            raise _unavailable()  # mix-up protection: the document must name our issuer
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not self._endpoint_ok(data.get(key)):
                raise _unavailable()
        if "end_session_endpoint" in data and not self._endpoint_ok(data["end_session_endpoint"]):
            data = {k: v for k, v in data.items() if k != "end_session_endpoint"}
        with self._lock:
            self._metadata, self._metadata_at, self._keys = data, time.monotonic(), None
        return data

    def _signing_key(self, kid: str | None) -> Any:
        for attempt in range(2):  # refetch once: the provider may have rotated its keys
            with self._lock:
                keys = self._keys
            if keys is None or attempt == 1:
                keys = jwt.PyJWKSet.from_dict(self._get_json(str(self.metadata()["jwks_uri"])))
                with self._lock:
                    self._keys = keys
            signing = [k for k in keys.keys if getattr(k, "public_key_use", None) in (None, "sig")]
            if kid is None:
                if len(signing) == 1:  # no kid: only unambiguous with one key
                    return signing[0].key
                continue
            for key in signing:
                if key.key_id == kid:
                    return key.key
        raise _rejected()

    def end_session_url(self) -> str | None:
        """RP-initiated logout (OpenID Connect RP-Initiated Logout 1.0), if the provider has
        it: the browser is sent there after Axiom's own session has ended. No ID token is
        kept, so ``client_id`` identifies Axiom; providers may then ask the user to confirm.
        The return address must be registered at the provider."""
        if self.settings.oidc_provider_logout == "off":
            return None
        try:
            endpoint = self.metadata().get("end_session_endpoint")
        except ApiError:
            return None  # the provider is unreachable: Axiom's own sign-out still counts
        if not isinstance(endpoint, str):
            return None
        query = {
            "client_id": self.settings.oidc_client_id,
            "post_logout_redirect_uri": f"{self.settings.public_url}/sign-in?signed_out=1",
        }
        sep = "&" if urlsplit(endpoint).query else "?"
        return f"{endpoint}{sep}{urlencode(query)}"

    def authorization_url(self, state: str, nonce: str, verifier: str) -> str:
        query = {
            "response_type": "code",
            "client_id": self.settings.oidc_client_id,
            "redirect_uri": self.redirect_uri,
            "scope": self.settings.oidc_scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
        return f"{self.metadata()['authorization_endpoint']}?{urlencode(query)}"

    def exchange(self, code: str, verifier: str, nonce: str) -> Identity:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.settings.oidc_client_id,
            "code_verifier": verifier,
        }
        auth: tuple[str, str] | None = None
        if self.settings.oidc_client_secret:
            auth = (self.settings.oidc_client_id, self.settings.oidc_client_secret)
        try:
            endpoint = str(self.metadata()["token_endpoint"])
            res = (
                self.http.post(endpoint, data=form, auth=auth)
                if auth
                else self.http.post(endpoint, data=form)
            )
        except httpx.HTTPError as exc:
            raise _unavailable() from exc
        if res.status_code != 200:
            raise _rejected()
        try:
            body = res.json()
        except ValueError as exc:
            raise _rejected() from exc
        token = body.get("id_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or len(token) > 16_384:
            raise _rejected()
        return self.verify_id_token(token, nonce)

    def verify_id_token(self, token: str, nonce: str) -> Identity:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") not in ALGORITHMS:
                raise _rejected()
            claims = jwt.decode(
                token,
                self._signing_key(header.get("kid")),
                algorithms=ALGORITHMS,
                audience=self.settings.oidc_client_id,
                issuer=self.settings.oidc_issuer,
                leeway=LEEWAY_S,
                options={"require": ["iss", "sub", "aud", "exp", "iat"]},
            )
        except jwt.PyJWTError as exc:
            raise _rejected() from exc
        aud = claims["aud"]
        if (
            isinstance(aud, list)
            and len(aud) > 1
            and claims.get("azp") != self.settings.oidc_client_id
        ):
            raise _rejected()
        if not nonce or not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise _rejected()
        iat = claims["iat"]
        now = time.time()
        if not isinstance(iat, int | float) or iat > now + LEEWAY_S:
            raise _rejected()
        if now - iat > MAX_TOKEN_AGE_S + LEEWAY_S:
            raise _rejected()  # an old token replayed into a new sign-in attempt
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject or len(subject) > MAX_SUBJECT:
            raise _rejected()
        email = claims.get("email")
        if isinstance(email, str):
            email = email.strip().lower()
            if not email or len(email) > MAX_EMAIL or email.count("@") != 1:
                email = None
        else:
            email = None
        return Identity(
            issuer=self.settings.oidc_issuer,
            subject=subject,
            email=email,
            email_verified=claims.get("email_verified") is True,
            name=str(claims.get("name") or claims.get("preferred_username") or "")[:200] or None,
        )

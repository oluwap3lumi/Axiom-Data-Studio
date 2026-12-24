"""OpenID Connect sign-in: authorization code flow with PKCE (RFC 7636) and ID token checks.

Every request to the provider goes through one ``httpx.Client``, which tests replace with a
fake provider. Checks on the ID token (OpenID Connect Core 1.0, section 3.1.3.7): signature
with a key from the provider's JWKS and an asymmetric algorithm only; issuer; audience and
authorized party; expiry, issued-at and not-before with 60 s leeway; the nonce of this
sign-in attempt.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from axiom_api.errors import ApiError
from axiom_api.settings import Settings

ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"]
LEEWAY_S = 60
METADATA_TTL_S = 3600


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
        data = res.json()
        if not isinstance(data, dict):
            raise _unavailable()
        return data

    def metadata(self) -> dict[str, Any]:
        with self._lock:
            if self._metadata and time.monotonic() - self._metadata_at < METADATA_TTL_S:
                return self._metadata
        issuer = self.settings.oidc_issuer
        data = self._get_json(f"{issuer}/.well-known/openid-configuration")
        if str(data.get("issuer", "")).rstrip("/") != issuer:
            raise _unavailable()  # mix-up protection: the document must name our issuer
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not str(data.get(key, "")).startswith(("https://", "http://")):
                raise _unavailable()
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
            for key in keys.keys:
                if kid is None or key.key_id == kid:
                    return key.key
        raise _rejected()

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
        token = res.json().get("id_token")
        if not isinstance(token, str):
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
        if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise _rejected()
        email = claims.get("email")
        return Identity(
            issuer=self.settings.oidc_issuer,
            subject=str(claims["sub"]),
            email=email.strip().lower() if isinstance(email, str) and email.strip() else None,
            email_verified=claims.get("email_verified") is True,
            name=str(claims.get("name") or claims.get("preferred_username") or "")[:200] or None,
        )

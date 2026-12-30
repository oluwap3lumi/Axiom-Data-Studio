"""A fake OpenID Connect provider for tests: real RSA signatures, real PKCE checks.

Plugged into ``OidcClient`` through an ``httpx.MockTransport``. ``approve`` plays the part
of the user signing in at the provider: it issues a one-time code for a state, nonce and
PKCE challenge taken from Axiom's authorization URL.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = "http://127.0.0.1:9999/realms/test"
CLIENT_ID = "axiom"


@dataclass
class FakeIdp:
    issuer: str = ISSUER
    client_id: str = CLIENT_ID
    key: Any = field(
        default_factory=lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048)
    )
    kid: str = "k1"
    codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    token_requests: list[dict[str, list[str]]] = field(default_factory=list)
    # Tests change these to make the provider misbehave.
    tamper: dict[str, Any] = field(default_factory=dict)

    def jwks(self) -> dict[str, Any]:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return {"keys": [jwk | {"kid": self.kid, "use": "sig", "alg": "RS256"}]}

    def id_token(
        self, claims: dict[str, Any], *, key: Any = None, alg: str = "RS256", kid: str | None = None
    ) -> str:
        return jwt.encode(claims, key or self.key, algorithm=alg, headers={"kid": kid or self.kid})

    def approve(
        self,
        authorize_url: str,
        sub: str,
        email: str | None,
        *,
        verified: bool = True,
        name: str = "",
    ) -> tuple[str, str]:
        """Return (code, state) as the provider would redirect back with them."""
        q = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        assert q["response_type"] == "code" and q["code_challenge_method"] == "S256"
        assert q["client_id"] == self.client_id
        code = secrets.token_urlsafe(16)
        self.codes[code] = {
            "challenge": q["code_challenge"],
            "redirect_uri": q["redirect_uri"],
            "claims": {
                "iss": self.issuer,
                "sub": sub,
                "aud": self.client_id,
                "iat": int(time.time()),
                "exp": int(time.time()) + 300,
                "nonce": q["nonce"],
                "email": email,
                "email_verified": verified,
                "name": name or sub,
            },
        }
        return code, q["state"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        base = urlsplit(self.issuer).path
        if path == f"{base}/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": self.tamper.get("metadata_issuer", self.issuer),
                    "authorization_endpoint": f"{self.issuer}/auth",
                    "token_endpoint": f"{self.issuer}/token",
                    "jwks_uri": f"{self.issuer}/certs",
                    **self.tamper.get(
                        "metadata", {"end_session_endpoint": f"{self.issuer}/logout"}
                    ),
                },
            )
        if path == f"{base}/certs":
            return httpx.Response(200, json=self.jwks())
        if path == f"{base}/token":
            form = parse_qs(request.content.decode())
            self.token_requests.append(form)
            grant = self.codes.pop(form.get("code", [""])[0], None)
            verifier = form.get("code_verifier", [""])[0]
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            if (
                grant is None
                or digest != grant["challenge"]
                or form["redirect_uri"][0] != grant["redirect_uri"]
            ):
                return httpx.Response(400, json={"error": "invalid_grant"})
            claims = grant["claims"] | self.tamper.get("claims", {})
            token = self.tamper.get("token") or self.id_token(claims, **self.tamper.get("sign", {}))
            return httpx.Response(
                200, json={"id_token": token, "access_token": "unused", "token_type": "Bearer"}
            )
        return httpx.Response(404)

    def http(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))

"""Local service-token authentication.

The token is generated once per workspace (``AXIOM_HOME/secrets/service_token``) and is
only held server-side: by this API and by the Next.js BFF, which proxies browser calls.
The browser never receives it. Local mode is not a multi-tenant security boundary.
"""

from __future__ import annotations

import hmac
import secrets
from pathlib import Path

from axiom_api.settings import Settings
from axiom_engine import keyfiles


def ensure_service_token(settings: Settings) -> str:
    if settings.service_token:
        return settings.service_token
    path: Path = settings.token_path
    if path.exists() or path.is_symlink():
        token = keyfiles.read_private(path, "service token file")  # owner-only (ADR-025)
        if len(token) >= 32:
            return token
        path.unlink()  # too short to be one Axiom made: replace it
    token = secrets.token_urlsafe(32)
    if not keyfiles.create_private(path, token):  # created concurrently
        return ensure_service_token(settings)
    return token


def token_matches(presented: str | None, expected: str) -> bool:
    if not presented:
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())

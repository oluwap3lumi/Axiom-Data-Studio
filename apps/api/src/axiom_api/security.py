"""Local service-token authentication.

The token is generated once per workspace (``AXIOM_HOME/secrets/service_token``) and is
only held server-side: by this API and by the Next.js BFF, which proxies browser calls.
The browser never receives it. Local mode is not a multi-tenant security boundary.
"""

from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path

from axiom_api.settings import Settings


def ensure_service_token(settings: Settings) -> str:
    if settings.service_token:
        return settings.service_token
    path: Path = settings.token_path
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    # Create with owner-only permissions where the OS supports POSIX modes.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    return token


def token_matches(presented: str | None, expected: str) -> bool:
    if not presented:
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())

"""Environment fingerprint recorded with every run for reproducibility.

The fingerprint records exact code/library versions; it does not claim bitwise
reproducibility across different hardware or library versions.
"""

from __future__ import annotations

import hashlib
import json
import platform
import sys
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version

_PACKAGES = ("axiom-engine", "duckdb", "pydantic")


def package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "unknown"


@lru_cache(maxsize=1)
def environment_fingerprint() -> dict[str, str]:
    env = {
        "python": platform.python_version(),
        "implementation": sys.implementation.name,
        "platform": platform.platform(terse=True),
        "machine": platform.machine(),
    }
    for pkg in _PACKAGES:
        env[pkg] = package_version(pkg)
    return env


def environment_hash(env: dict[str, str] | None = None) -> str:
    data = json.dumps(env or environment_fingerprint(), sort_keys=True).encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()

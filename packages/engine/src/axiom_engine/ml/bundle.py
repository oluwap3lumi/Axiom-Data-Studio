"""Trusted model bundles: locally generated, authenticated, environment-checked.

scikit-learn estimators can only be persisted with pickle, and unpickling untrusted bytes
executes arbitrary code. Axiom therefore:

* never imports model files (no upload or import endpoint exists);
* signs every bundle it writes with HMAC-SHA256 under a per-workspace secret key
  (``<workspace>/secrets/model_signing_key``, generated locally, excluded from backups);
* verifies the tag (constant-time) **before** unpickling, and also the content digest held in
  metadata, then refuses bundles produced by a different scikit-learn/Python version
  (pickles are not a stable format across versions).

This protects against substituted or corrupted artifact files. It is not a defence against an
attacker who can already read the workspace secret key (that attacker controls the machine).
"""

from __future__ import annotations

import hashlib
import hmac
import io
import os
import pickle
import secrets
import stat
from pathlib import Path
from typing import Any

from axiom_engine.environment import environment_fingerprint, package_version
from axiom_engine.errors import EngineError

FORMAT = "axiom-model/1"
KEY_BYTES = 32


def _bundle_environment() -> dict[str, str]:
    env = environment_fingerprint()
    return {
        "python": env["python"],
        "scikit-learn": package_version("scikit-learn"),
        "numpy": package_version("numpy"),
        "statsmodels": package_version("statsmodels"),
    }


class ModelSigner:
    def __init__(self, key: bytes) -> None:
        if len(key) < KEY_BYTES:
            raise ValueError("model signing key too short")
        self._key = key

    @classmethod
    def for_workspace(cls, root: Path) -> ModelSigner:
        """Load (or create once) the workspace key under ``<root>/secrets``."""
        path = root / "secrets" / "model_signing_key"
        if path.is_file():
            if path.is_symlink():
                raise EngineError("unsafe_path", "The model signing key is a symbolic link.")
            key = bytes.fromhex(path.read_text(encoding="ascii").strip())
            return cls(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_bytes(KEY_BYTES)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            fd = os.open(path, flags, stat.S_IRUSR | stat.S_IWUSR)
        except FileExistsError:  # created concurrently by another process
            return cls.for_workspace(root)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(key.hex())
        return cls(key)

    def tag(self, data: bytes) -> str:
        return hmac.new(self._key, data, hashlib.sha256).hexdigest()

    def dump(self, bundle: dict[str, Any], path: Path) -> str:
        """Write the bundle and return its HMAC tag (stored in metadata, not in the file)."""
        payload = {"format": FORMAT, "environment": _bundle_environment(), **bundle}
        buf = io.BytesIO()
        pickle.dump(payload, buf, protocol=5)
        data = buf.getvalue()
        path.write_bytes(data)
        return self.tag(data)

    def load(self, path: Path, expected_tag: str) -> dict[str, Any]:
        data = path.read_bytes()
        if not hmac.compare_digest(self.tag(data), expected_tag):
            raise EngineError(
                "model_signature_invalid",
                "The model file is not authenticated by this workspace (it was replaced, "
                "corrupted, or created in another workspace). Retrain it from its recorded "
                "configuration.",
            )
        bundle = pickle.loads(data)  # noqa: S301 - authenticated above
        if not isinstance(bundle, dict) or bundle.get("format") != FORMAT:
            raise EngineError("model_format_unsupported", "Unsupported model bundle format.")
        if bundle.get("environment") != _bundle_environment():
            raise EngineError(
                "model_environment_mismatch",
                "This model was trained with different library versions "
                f"({bundle.get('environment')}); retrain it in the current environment.",
            )
        return bundle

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
import pickle
import secrets
from pathlib import Path
from typing import Any

from axiom_engine import keyfiles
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
        if path.exists() or path.is_symlink():
            text = keyfiles.read_private(path, "model signing key")  # owner-only (ADR-025)
            try:
                return cls(bytes.fromhex(text))
            except ValueError as exc:
                raise EngineError("key_file_invalid", "The model signing key is damaged.") from exc
        key = secrets.token_bytes(KEY_BYTES)
        if not keyfiles.create_private(path, key.hex()):  # created concurrently
            return cls.for_workspace(root)
        return cls(key)

    @property
    def key_id(self) -> str:
        """Fingerprint of the key (never the key): sha256 of a label and the key, 16 hex."""
        return hashlib.sha256(b"axiom-model-key\n" + self._key).hexdigest()[:16]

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

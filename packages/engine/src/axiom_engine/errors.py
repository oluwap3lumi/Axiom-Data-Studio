"""Engine error types.

Engine errors carry a stable machine-readable ``code`` and a *safe* message that never
contains raw data values, file system paths or stack traces. Callers (API, runner, CLI)
may surface ``code``/``message``/``details`` to users directly.
"""

from __future__ import annotations

from typing import Any


class EngineError(Exception):
    """A domain error with a stable code and a user-safe message."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}


class OperationCancelledError(EngineError):
    """Raised when cooperative cancellation is observed."""

    def __init__(self) -> None:
        super().__init__("cancelled", "The operation was cancelled before completion.")

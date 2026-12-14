"""The production handlers, plus a marker file written when SciPy's bootstrap really starts.

Lets a test cancel *inside* the computation instead of guessing with a fixed sleep (job
start-up and cold SciPy imports vary by many seconds between machines and loads).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from axiom_runner.handlers import HANDLERS as REAL_HANDLERS
from axiom_runner.handlers import JobContext

__all__ = ["HANDLERS", "MARKER_ENV", "JobContext"]
MARKER_ENV = "AXIOM_TEST_BOOTSTRAP_MARKER"


def analysis_with_marker(ctx: JobContext) -> dict[str, Any]:
    from scipy import stats

    real = stats.bootstrap

    def marked(*args: Any, **kwargs: Any) -> Any:
        Path(os.environ[MARKER_ENV]).write_text("started", encoding="utf-8")
        return real(*args, **kwargs)

    stats.bootstrap = marked
    return REAL_HANDLERS["analysis.run"](ctx)


HANDLERS = {**REAL_HANDLERS, "analysis.run": analysis_with_marker}

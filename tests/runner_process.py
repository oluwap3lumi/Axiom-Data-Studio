"""Run a runner in its own process from pickled test settings (worker-termination tests).

Usage: python -m tests.runner_process SETTINGS.pickle
The pickle is written by the test itself (never user input).
"""

from __future__ import annotations

import pickle
import sys
from pathlib import Path

from axiom_api.state import AppState
from axiom_runner.worker import Runner


def main() -> None:
    settings = pickle.loads(Path(sys.argv[1]).read_bytes())  # noqa: S301 - written by the test
    Runner(AppState.build(settings, purpose="runner")).serve()


if __name__ == "__main__":
    main()

"""Runner entry point: ``axiom-runner``. Stops gracefully on SIGINT/SIGTERM/SIGBREAK."""

from __future__ import annotations

import logging
import os
import signal
from types import FrameType

from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.worker import Runner

# Secrets the runner and its jobs never use. Job processes inherit the runner's environment,
# so these are removed once the settings are read (P8.3).
UNNEEDED_SECRETS = ("AXIOM_OIDC_CLIENT_SECRET", "AXIOM_SERVICE_TOKEN", "ANTHROPIC_API_KEY")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings.from_env()
    for name in UNNEEDED_SECRETS:
        os.environ.pop(name, None)
    runner = Runner(AppState.build(settings))

    def _stop(signum: int, _frame: FrameType | None) -> None:
        logging.getLogger("axiom.runner").info("signal %s received; stopping", signum)
        runner.stop_event.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, _stop)
    runner.serve()


if __name__ == "__main__":
    main()

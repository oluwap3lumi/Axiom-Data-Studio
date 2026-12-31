"""Runner entry point: ``axiom-runner``. Stops gracefully on SIGINT/SIGTERM/SIGBREAK."""

from __future__ import annotations

import logging
import os
import signal
from types import FrameType

from axiom_api import observability
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.worker import Runner

# Secrets job processes never use. They inherit the runner's environment, so these are
# removed once the settings are read (P8.3). The connector key stays in the runner's settings
# only: the runner decrypts the one secret a connector job needs (P8.4).
UNNEEDED_SECRETS = (
    "AXIOM_OIDC_CLIENT_SECRET",
    "AXIOM_SERVICE_TOKEN",
    "ANTHROPIC_API_KEY",
    "AXIOM_SECRETS_KEY",
    "AXIOM_METRICS_TOKEN",
    "AXIOM_SIGNING_KEY",
    "AXIOM_SECRETS_PREVIOUS_KEYS",
)


def main() -> None:
    settings = Settings.from_env()
    observability.configure_logging(settings, "runner")
    for name in UNNEEDED_SECRETS:
        os.environ.pop(name, None)
        os.environ.pop(name + "_FILE", None)  # ADR-025: the path to it, too
    runner = Runner(AppState.build(settings, purpose="runner"))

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

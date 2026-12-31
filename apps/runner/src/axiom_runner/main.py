"""Runner entry point: ``axiom-runner``. Stops gracefully on SIGINT/SIGTERM/SIGBREAK.

``axiom-runner --check`` prints the production host checks (ADR-026) as JSON without
starting the runner or changing anything; exit code 1 when a check fails.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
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


def check(settings: Settings) -> int:
    """Read-only: the host checks a production runner must pass (axiom-runner --check)."""
    from axiom_runner import cgroups, hardening  # noqa: PLC0415

    root = None
    try:
        root = cgroups.inspect(settings.job_cgroup_root)
    except cgroups.CgroupError as exc:
        print(f"job cgroups: {exc}", file=sys.stderr)
    result = hardening.report(hardening.run_checks(settings, root, create_marker=False))
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="axiom-runner", description="Axiom job runner")
    parser.add_argument(
        "--check", action="store_true", help="print the production host checks and exit"
    )
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    if args.check:
        raise SystemExit(check(settings))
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

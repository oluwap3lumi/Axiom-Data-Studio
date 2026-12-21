"""Every job starts a fresh process, so what it imports is paid on every job."""

from __future__ import annotations

import subprocess
import sys


def test_job_processes_do_not_load_the_web_framework_or_migrations() -> None:
    code = (
        "import sys, axiom_runner.child, axiom_runner.handlers;"
        "print([m for m in ('fastapi', 'alembic', 'uvicorn', 'anthropic') if m in sys.modules])"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert res.stdout.strip() == "[]"

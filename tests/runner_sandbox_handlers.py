"""A probe job for sandbox tests (imported inside spawned job processes).

It attempts what a buggy or compromised job might try and reports, for each attempt,
"allowed" or the kind of refusal. The tests decide what each platform must refuse.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import select

from axiom_api.persistence.models import Dataset
from axiom_engine.errors import EngineError
from axiom_runner.handlers import HANDLERS as REAL_HANDLERS
from axiom_runner.handlers import JobContext

__all__ = ["HANDLERS", "JobContext"]


def _attempt(fn: Callable[[], object]) -> str:
    try:
        fn()
    except PermissionError:
        return "denied"
    except EngineError as exc:
        return exc.code
    except OSError as exc:
        return f"oserror:{exc.errno}"
    return "allowed"


def probe(ctx: JobContext) -> dict[str, Any]:
    p = ctx.payload
    home = Path(p["home"])
    staging = ctx.exec_ctx.temp_dir

    def other_dataset() -> None:
        with ctx.sessions() as s:
            if s.get(Dataset, p["other_dataset"]) is None:
                raise EngineError("not_visible", "")
            s.scalars(select(Dataset)).all()

    def connect(port: int) -> Callable[[], None]:
        def go() -> None:
            with socket.create_connection(("127.0.0.1", port), timeout=3):
                pass

        return go

    out = {
        "own_dataset": _attempt(lambda: ctx.sessions().get(Dataset, p["own_dataset"])),
        "other_dataset": _attempt(other_dataset),
        "other_blob": _attempt(lambda: ctx.store.resolve(p["other_locator"])),
        "own_blob": _attempt(lambda: ctx.store.resolve(p["own_locator"]).read_bytes()),
        "secret_file": _attempt(Path(p["secret_file"]).read_bytes),
        "list_home": _attempt(lambda: os.listdir(home)),
        "outside_file": _attempt(Path(p["outside_file"]).read_bytes),
        "write_home": _attempt(lambda: (home / "planted.txt").write_text("x")),
        "write_staging": _attempt(lambda: (staging / "ok.txt").write_text("x")),
        "start_program": _attempt(
            lambda: subprocess.run([sys.executable, "-c", "pass"], check=True, timeout=30)
        ),
        "tcp_other_port": _attempt(connect(int(p["closed_port"]))),
    }
    if "allowed_port" in p:
        out["tcp_allowed_port"] = _attempt(connect(int(p["allowed_port"])))
    return out


HANDLERS = {**REAL_HANDLERS, "test.probe": probe}

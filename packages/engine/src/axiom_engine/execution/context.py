"""Per-operation execution context: bounded DuckDB connections and cooperative cancellation.

Each operation gets its own in-memory DuckDB connection (never a shared writable database
file). The caller (runner) may call :meth:`ExecutionContext.cancel` from another thread;
this sets a flag checked between steps and interrupts any running DuckDB query.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import duckdb

from axiom_engine.errors import OperationCancelledError


@dataclass(frozen=True)
class ResourceLimits:
    threads: int = 4
    memory_limit: str = "2GiB"  # DuckDB target, not a hard process-wide guarantee


class ExecutionContext:
    def __init__(self, temp_dir: Path, limits: ResourceLimits | None = None) -> None:
        self.temp_dir = temp_dir
        self.limits = limits or ResourceLimits()
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._connections: list[duckdb.DuckDBPyConnection] = []

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            for con in self._connections:
                with contextlib.suppress(duckdb.Error):  # may already be closed
                    con.interrupt()

    def check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise OperationCancelledError

    @contextmanager
    def connect(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """A fresh in-memory DuckDB connection with explicit resource settings.

        Extension auto-install/auto-load is disabled. External file access stays enabled
        because trusted engine code reads/writes staged files; no user SQL runs here.
        """
        self.check_cancelled()
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        con = duckdb.connect(
            ":memory:",
            config={
                "threads": self.limits.threads,
                "memory_limit": self.limits.memory_limit,
                "temp_directory": str(self.temp_dir / "duckdb_tmp"),
                "autoinstall_known_extensions": False,
                "autoload_known_extensions": False,
                "preserve_insertion_order": True,
            },
        )
        with self._lock:
            self._connections.append(con)
        try:
            yield con
        except duckdb.InterruptException as exc:
            if self._cancelled.is_set():
                raise OperationCancelledError from exc
            raise
        finally:
            with self._lock:
                self._connections.remove(con)
            con.close()

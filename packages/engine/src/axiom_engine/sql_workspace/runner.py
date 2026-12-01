"""Bounded execution of a checked query in an isolated subprocess.

The worker process: opens a private in-memory DuckDB; loads only the approved snapshots as
tables using trusted code (refusing tables over the row limit); then **locks down** the
connection (``enable_external_access=false``, ``lock_configuration=true``; extension
auto-install/auto-load were never enabled) before executing user SQL wrapped in a LIMIT.
The parent enforces a wall-clock timeout by terminating the process.

This is defence in depth for a local, single-user tool — not a sandbox for untrusted
multi-tenant use. Do not expose this on a public service.
"""

from __future__ import annotations

import multiprocessing as mp
import time
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import duckdb

from axiom_engine.contracts.schema import quote_ident, quote_literal
from axiom_engine.errors import EngineError
from axiom_engine.profiling.basic import json_scalar

MAX_RESULT_ROWS = 5000
MAX_TIMEOUT_S = 120.0


@dataclass(frozen=True)
class QueryLimits:
    max_rows: int = 1000
    timeout_s: float = 30.0
    threads: int = 2
    memory_limit: str = "1GiB"
    max_table_rows: int = 5_000_000


@dataclass
class QueryResult:
    columns: list[str]
    physical_types: list[str]
    rows: list[list[Any]]
    truncated: bool
    elapsed_ms: int


def _worker(conn: Connection, sql: str, tables: dict[str, str], limits: QueryLimits) -> None:
    try:
        con = duckdb.connect(
            ":memory:",
            config={
                "threads": limits.threads,
                "memory_limit": limits.memory_limit,
                "autoinstall_known_extensions": False,
                "autoload_known_extensions": False,
            },
        )
        for alias, path in tables.items():
            src = f"read_parquet({quote_literal(path)})"
            count = con.execute(f"SELECT count(*) FROM {src}").fetchone()
            if count and int(count[0]) > limits.max_table_rows:
                conn.send(
                    {
                        "error": (
                            "table_too_large",
                            f"'{alias}' exceeds {limits.max_table_rows:,} rows for interactive "
                            "SQL.",
                        )
                    }
                )
                return
            con.execute(f"CREATE TABLE {quote_ident(alias)} AS SELECT * FROM {src}")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        started = time.perf_counter()
        cur = con.execute(f"SELECT * FROM ({sql}) AS __axiom_q LIMIT {limits.max_rows + 1}")
        rows = cur.fetchall()
        desc = cur.description or []
        conn.send(
            {
                "columns": [str(d[0]) for d in desc],
                "types": [str(d[1]) for d in desc],
                "rows": [[json_scalar(v) for v in r] for r in rows[: limits.max_rows]],
                "truncated": len(rows) > limits.max_rows,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
        )
    except duckdb.Error as exc:
        conn.send({"error": ("query_failed", str(exc).splitlines()[0][:300])})
    finally:
        conn.close()


def run_query(sql: str, tables: dict[str, Path], limits: QueryLimits) -> QueryResult:
    if not 1 <= limits.max_rows <= MAX_RESULT_ROWS:
        raise EngineError("invalid_parameter", f"max_rows must be 1..{MAX_RESULT_ROWS}.")
    if not 0 < limits.timeout_s <= MAX_TIMEOUT_S:
        raise EngineError("invalid_parameter", f"timeout must be at most {MAX_TIMEOUT_S:.0f}s.")
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_worker,
        args=(child, sql, {k: str(v) for k, v in tables.items()}, limits),
        daemon=True,
    )
    proc.start()
    child.close()
    try:
        if not parent.poll(limits.timeout_s):
            raise EngineError(
                "query_timeout", f"The query exceeded {limits.timeout_s:.0f}s and was stopped."
            )
        message: dict[str, Any] = parent.recv()
    except EOFError as exc:
        raise EngineError(
            "query_failed", "The query process ended unexpectedly (possibly out of memory)."
        ) from exc
    finally:
        if proc.is_alive():
            proc.terminate()
        proc.join(5)
        parent.close()
    if "error" in message:
        code, text = message["error"]
        raise EngineError(str(code), str(text))
    return QueryResult(
        columns=message["columns"],
        physical_types=message["types"],
        rows=message["rows"],
        truncated=bool(message["truncated"]),
        elapsed_ms=int(message["elapsed_ms"]),
    )

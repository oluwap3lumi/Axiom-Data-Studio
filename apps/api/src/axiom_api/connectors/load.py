"""Turning extracted rows into a dataset snapshot (P8.4).

The extract lands in a table of the job's DuckDB. ``finish`` compares its schema with the
previous load (drift), merges incremental rows by key, and writes the result sorted, with
one thread, so the same content always gives the same file and digest. A load whose result
equals the previous version's is reported ``unchanged`` and creates no new version, so
running a load twice is harmless (idempotent).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from axiom_api.connectors.contracts import LoadSpec
from axiom_engine.contracts.schema import quote_ident, quote_literal
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext

FRESH = "axiom_fresh"
_SRC = "__axiom_src"


@dataclass
class LoadOutcome:
    path: Path
    rows: int
    fresh_rows: int
    columns: list[tuple[str, str]]
    drift: dict[str, Any]
    watermark: dict[str, Any] | None
    warnings: list[dict[str, Any]] = field(default_factory=list)


def create_fresh(
    con: duckdb.DuckDBPyConnection,
    cols: list[tuple[str, str]],
    batches: Iterable[list[tuple[Any, ...]]],
    *,
    max_rows: int,
    ctx: ExecutionContext,
) -> int:
    if not cols:
        raise EngineError("connector_no_columns", "The source has no columns Axiom can read.")
    ddl = ", ".join(f"{quote_ident(n)} {t}" for n, t in cols)
    con.execute("SET TimeZone = 'UTC'")  # watermarks and output do not depend on the machine
    con.execute(f"CREATE TABLE {FRESH} ({ddl})")
    # Column-wise insert (one statement per batch): row-by-row executemany is ~60x slower.
    select = ", ".join(f"unnest(${i + 1}::{t}[])" for i, (_, t) in enumerate(cols))
    insert = f"INSERT INTO {FRESH} SELECT {select}"
    total = 0
    for batch in batches:
        ctx.check_cancelled()
        total += len(batch)
        if total > max_rows:
            raise EngineError(
                "connector_limit_exceeded",
                "The source returned more rows than the load limit.",
                {"max_rows": max_rows},
            )
        if batch:
            try:
                con.execute(insert, [list(col) for col in zip(*batch, strict=True)])
            except duckdb.Error as exc:
                raise EngineError(
                    "connector_bad_value",
                    "A source value does not fit its column type.",
                    {"reason": type(exc).__name__},
                ) from exc
    return total


def infer_records(
    records: Iterable[dict[str, Any]], max_rows: int
) -> tuple[list[tuple[str, str]], Iterator[list[tuple[Any, ...]]], list[dict[str, Any]]]:
    """Columns (first appearance order) and typed rows for JSON records."""
    rows: list[dict[str, Any]] = []
    for r in records:
        rows.append(r)
        if len(rows) > max_rows:
            raise EngineError(
                "connector_limit_exceeded",
                "The source returned more rows than the load limit.",
                {"max_rows": max_rows},
            )
    names: dict[str, set[str]] = {}
    for r in rows:
        for k, v in r.items():
            kinds = names.setdefault(k, set())
            if v is not None:
                kinds.add("bool" if isinstance(v, bool) else type(v).__name__)
    cols: list[tuple[str, str]] = []
    warnings: list[dict[str, Any]] = []
    as_text: set[str] = set()
    for name, kinds in names.items():
        if kinds <= {"bool"} and kinds:
            t = "BOOLEAN"
        elif kinds and kinds <= {"int"}:
            t = "BIGINT"
        elif kinds and kinds <= {"int", "float"}:
            t = "DOUBLE"
        else:
            t = "VARCHAR"
            if len(kinds) > 1:
                as_text.add(name)
                warnings.append(
                    {
                        "code": "mixed_types_as_text",
                        "message": "Values of different types were stored as text.",
                        "column": name,
                    }
                )
        cols.append((name, t))
    order = [n for n, _ in cols]

    def batches() -> Iterator[list[tuple[Any, ...]]]:
        for i in range(0, len(rows), 5000):
            yield [
                tuple(
                    (None if r.get(n) is None else str(r.get(n))) if n in as_text else r.get(n)
                    for n in order
                )
                for r in rows[i : i + 5000]
            ]

    return cols, batches(), warnings


def _describe(con: duckdb.DuckDBPyConnection, relation: str) -> list[tuple[str, str]]:
    return [
        (str(r[0]), str(r[1])) for r in con.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()
    ]


def drift(previous: list[tuple[str, str]], fresh: list[tuple[str, str]]) -> dict[str, Any]:
    prev, new = dict(previous), dict(fresh)
    return {
        "added": [n for n in new if n not in prev],
        "removed": [n for n in prev if n not in new],
        "retyped": [
            {"column": n, "before": prev[n], "after": new[n]}
            for n in new
            if n in prev and prev[n] != new[n]
        ],
    }


def finish(
    con: duckdb.DuckDBPyConnection,
    *,
    spec: LoadSpec,
    previous: Path | None,
    out: Path,
    fresh_rows: int,
) -> LoadOutcome:
    fresh_cols = _describe(con, FRESH)
    names = [n for n, _ in fresh_cols]
    for col in [*spec.key_columns, *([spec.watermark_column] if spec.watermark_column else [])]:
        if col not in names:
            raise EngineError(
                "connector_column_missing",
                "A key or watermark column is not in the source.",
                {"column": col},
            )
    prev_rel = f"read_parquet({quote_literal(str(previous))})" if previous else None
    report = (
        drift(_describe(con, prev_rel) if prev_rel else [], fresh_cols)
        if prev_rel
        else {
            "added": [],
            "removed": [],
            "retyped": [],
        }
    )
    changed = bool(report["added"] or report["removed"] or report["retyped"])
    if prev_rel and changed:
        breaking = bool(report["removed"] or report["retyped"])
        if spec.drift_policy == "strict" or breaking:
            raise EngineError(
                "connector_schema_drift",
                "The source's columns changed in a way this load does not accept.",
                {"policy": spec.drift_policy, **report},
            )
    keys = ", ".join(quote_ident(k) for k in spec.key_columns)
    if spec.key_columns:
        null_keys = con.execute(
            f"SELECT count(*) FROM {FRESH} WHERE "
            + " OR ".join(f"{quote_ident(k)} IS NULL" for k in spec.key_columns)
        ).fetchone()
        if null_keys and null_keys[0]:
            raise EngineError(
                "connector_key_null",
                "Some rows have no value in a key column.",
                {"rows": int(null_keys[0])},
            )
        dupes = con.execute(
            f"SELECT count(*) FROM (SELECT {keys} FROM {FRESH} GROUP BY {keys} HAVING count(*) > 1)"
        ).fetchone()
        if dupes and dupes[0]:
            raise EngineError(
                "connector_key_not_unique",
                "The key columns do not identify rows uniquely in the source.",
                {"duplicate_keys": int(dupes[0])},
            )
    if spec.mode == "incremental" and prev_rel:
        wm = quote_ident(str(spec.watermark_column))
        final = (
            f"SELECT * EXCLUDE ({_SRC}) FROM ("
            f"SELECT *, 0 AS {_SRC} FROM {prev_rel} UNION ALL BY NAME "
            f"SELECT *, 1 AS {_SRC} FROM {FRESH}) "
            f"QUALIFY row_number() OVER (PARTITION BY {keys} ORDER BY {wm} DESC NULLS LAST, "
            f"{_SRC} DESC) = 1"
        )
    else:
        final = f"SELECT * FROM {FRESH}"
    con.execute("SET threads = 1")  # one writer: identical content gives an identical file
    con.execute(f"CREATE TABLE axiom_final AS {final}")
    con.execute(
        f"COPY (SELECT * FROM axiom_final ORDER BY ALL) TO {quote_literal(str(out))} "
        "(FORMAT parquet, COMPRESSION zstd)"
    )
    count = con.execute("SELECT count(*) FROM axiom_final").fetchone()
    watermark = None
    if spec.watermark_column:
        wm_type = dict(_describe(con, "axiom_final"))[spec.watermark_column]
        top = con.execute(
            f"SELECT max({quote_ident(spec.watermark_column)}) FROM axiom_final"
        ).fetchone()
        if top and top[0] is not None:
            watermark = {"column": spec.watermark_column, "type": wm_type, "value": _text(top[0])}
    return LoadOutcome(
        path=out,
        rows=int(count[0]) if count else 0,
        fresh_rows=fresh_rows,
        columns=_describe(con, "axiom_final"),
        drift=report,
        watermark=watermark,
    )


def _text(value: Any) -> str:
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    return str(value)


def watermark_param(watermark: dict[str, Any] | None) -> Any:
    """The stored watermark as a typed query parameter (None: read everything)."""
    if not watermark:
        return None
    t, v = str(watermark["type"]).upper(), str(watermark["value"])
    if t in ("BIGINT", "INTEGER", "SMALLINT", "TINYINT", "HUGEINT"):
        return int(v)
    if t.startswith("DECIMAL"):
        return Decimal(v)
    if t == "DOUBLE":
        return float(v)
    if t == "DATE":
        return dt.date.fromisoformat(v)
    if t.startswith("TIMESTAMP"):
        return dt.datetime.fromisoformat(v)
    return v

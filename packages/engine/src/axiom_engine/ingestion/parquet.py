"""Parquet inspection/import.

Source values are already typed. Confirmed target types are applied with ``TRY_CAST``; a
row whose non-null value cannot be cast is **rejected with evidence** (never silently set to
null). Nested types (struct/list/map) are suggested as text. Encrypted Parquet ("PARE") is
rejected.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.ingestion import (
    MAX_REJECT_EVIDENCE,
    MAX_SAMPLE_ROWS,
    ImportOptions,
    ImportOutcome,
    InspectedColumn,
    RejectedRow,
    SourceFormat,
    SourceInspection,
)
from axiom_engine.contracts.schema import (
    MAX_COLUMNS,
    ColumnSchema,
    LogicalType,
    duckdb_type,
    logical_from_duckdb,
    quote_ident,
    quote_literal,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.common import PARQUET_LOCATION, finalize_import
from axiom_engine.ingestion.csv import suggest_names

_NESTED_MARKERS = ("STRUCT", "MAP", "UNION", "[]", "LIST")
MAX_RAW_VALUE_CHARS = 500


def validate_parquet(path: Path) -> None:
    size = path.stat().st_size
    if size < 12:
        raise EngineError("parquet_invalid", "The file is too small to be Parquet.")
    with path.open("rb") as fh:
        head = fh.read(4)
        fh.seek(-4, 2)
        tail = fh.read(4)
    if head == b"PARE" or tail == b"PARE":
        raise EngineError("parquet_encrypted", "Encrypted Parquet files are not supported.")
    if head != b"PAR1" or tail != b"PAR1":
        raise EngineError("parquet_invalid", "The file is not a valid Parquet file.")


def _describe(con: duckdb.DuckDBPyConnection, lit: str) -> list[tuple[str, str]]:
    try:
        rows = con.execute(f"DESCRIBE SELECT * FROM read_parquet({lit})").fetchall()
    except duckdb.InterruptException:
        raise
    except duckdb.Error as exc:
        raise EngineError("parquet_invalid", "The Parquet file could not be read.") from exc
    if len(rows) > MAX_COLUMNS:
        raise EngineError("too_many_columns", f"The file has more than {MAX_COLUMNS} columns.")
    return [(str(r[0]), str(r[1])) for r in rows]


def _is_nested(type_name: str) -> bool:
    upper = type_name.upper()
    return any(m in upper for m in _NESTED_MARKERS)


def inspect_parquet(path: Path, ctx: ExecutionContext) -> SourceInspection:
    validate_parquet(path)
    lit = quote_literal(str(path))
    warnings: list[Notice] = []
    with ctx.connect() as con:
        cols = _describe(con, lit)
        count = con.execute(f"SELECT count(*) FROM read_parquet({lit})").fetchone()
        casts = ", ".join(f"CAST({quote_ident(n)} AS VARCHAR)" for n, _ in cols)
        sample = con.execute(
            f"SELECT {casts} FROM read_parquet({lit}) LIMIT {MAX_SAMPLE_ROWS}"
        ).fetchall()
    names = suggest_names([n for n, _ in cols])
    inspected: list[InspectedColumn] = []
    for i, (name, type_name) in enumerate(cols):
        if _is_nested(type_name):
            logical, precision, scale = LogicalType.STRING, None, None
            warnings.append(
                Notice(
                    code="nested_as_text",
                    message="Nested values will be stored as text.",
                    column=names[i],
                )
            )
        else:
            logical, precision, scale = logical_from_duckdb(type_name)
        inspected.append(
            InspectedColumn(
                index=i,
                source_name=name,
                suggested_name=names[i],
                detected_physical_type=type_name,
                suggested_type=logical,
                precision=precision,
                scale=scale,
            )
        )
    return SourceInspection(
        format=SourceFormat.PARQUET,
        total_rows=int(count[0]) if count else None,
        columns=inspected,
        sample_rows=[[None if v is None else str(v) for v in r] for r in sample],
        sample_row_count=len(sample),
        inference_note="Types were read from the Parquet schema. Every value is checked "
        "against the confirmed type during import; rows with values that cannot be "
        "converted are rejected with row numbers.",
        warnings=warnings,
    )


def import_parquet(
    path: Path, options: ImportOptions, out_dir: Path, ctx: ExecutionContext
) -> tuple[ImportOutcome, Path, Path | None]:
    validate_parquet(path)
    out_dir.mkdir(parents=True, exist_ok=True)
    parquet_path = out_dir / "normalized.parquet"
    rejects_path = out_dir / "rejects.json"
    lit = quote_literal(str(path))
    with ctx.connect() as con:
        con.execute("SET TimeZone = 'UTC'")
        cols = _describe(con, lit)
        if len(cols) != len(options.columns):
            raise EngineError(
                "column_count_mismatch",
                f"The file has {len(cols)} columns but {len(options.columns)} were configured.",
                {"source_columns": len(cols), "configured_columns": len(options.columns)},
            )
        select_parts: list[str] = []
        failures: list[tuple[str, str, str, str]] = []  # (condition, user name, type, src expr)
        for spec in options.columns:
            if not spec.include:
                continue
            src = quote_ident(cols[spec.source_index][0])
            target = duckdb_type(
                ColumnSchema(
                    name=spec.name,
                    logical_type=spec.logical_type,
                    precision=spec.precision,
                    scale=spec.scale,
                )
            )
            expr = f"TRY_CAST({src} AS {target})"
            select_parts.append(f"{expr} AS {quote_ident(spec.name)}")
            failures.append((f"({src} IS NOT NULL AND {expr} IS NULL)", spec.name, target, src))
        bad = " OR ".join(f[0] for f in failures) or "false"
        source = f"read_parquet({lit}, file_row_number=true)"
        ctx.check_cancelled()
        try:
            con.execute(
                f"COPY (SELECT {', '.join(select_parts)} FROM {source} WHERE NOT ({bad}) "
                f"ORDER BY file_row_number) TO {quote_literal(str(parquet_path))} "
                "(FORMAT parquet, COMPRESSION zstd)"
            )
            count_row = con.execute(f"SELECT count(*) FROM {source} WHERE {bad}").fetchone()
            rejected = int(count_row[0]) if count_row else 0
            evidence: list[RejectedRow] = []
            if rejected:
                per_column = " UNION ALL ".join(
                    f"SELECT file_row_number, {i} AS k, "
                    f"left(CAST({src} AS VARCHAR), {MAX_RAW_VALUE_CHARS}) AS raw "
                    f"FROM {source} WHERE {cond}"
                    for i, (cond, _, _, src) in enumerate(failures)
                )
                rows = con.execute(
                    f"SELECT * FROM ({per_column}) ORDER BY 1, 2 LIMIT {MAX_REJECT_EVIDENCE}"
                ).fetchall()
                for row_no, k, raw in rows:
                    _, name, target, _ = failures[int(k)]
                    evidence.append(
                        RejectedRow(
                            line=int(row_no) + 1,
                            column=name,
                            error_type="CAST",
                            message=f"Value in column {name!r} could not be converted to {target}.",
                            raw_line=None if raw is None else str(raw),
                        )
                    )
            total = con.execute(
                f"SELECT count(*) FROM read_parquet({quote_literal(str(parquet_path))})"
            ).fetchone()
        except duckdb.InterruptException:
            raise
        except duckdb.Error as exc:
            raise EngineError(
                "parquet_import_failed", "The Parquet file could not be converted."
            ) from exc
    return finalize_import(
        options=options,
        rejected=rejected,
        evidence=evidence,
        row_count=int(total[0]) if total else 0,
        warnings=[],
        parquet_path=parquet_path,
        rejects_path=rejects_path,
        location_label=PARQUET_LOCATION,
    )

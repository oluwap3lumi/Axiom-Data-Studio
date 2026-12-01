"""Bounded scatter-plot points for two numeric columns.

``n_pairs`` (rows where both values are finite) is exact. When it exceeds ``max_points``
the plotted points are a seeded, single-threaded reservoir sample and are labelled as such.
"""

from __future__ import annotations

from pathlib import Path

from axiom_engine.contracts.profile import ScatterResult
from axiom_engine.contracts.schema import NUMERIC_TYPES, DatasetSchema, quote_ident, quote_literal
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext

MAX_POINTS_LIMIT = 5000


def scatter_points(
    path: Path,
    schema: DatasetSchema,
    x: str,
    y: str,
    ctx: ExecutionContext,
    *,
    max_points: int = 2000,
    seed: int = 42,
) -> ScatterResult:
    cols = {c.name: c for c in schema.columns}
    for name in (x, y):
        col = cols.get(name)
        if col is None:
            raise EngineError("unknown_column", "The requested column does not exist.")
        if col.logical_type not in NUMERIC_TYPES:
            raise EngineError("not_numeric", "Scatter plots need two numeric columns.")
    if not 1 <= max_points <= MAX_POINTS_LIMIT:
        raise EngineError("invalid_parameter", f"max_points must be 1..{MAX_POINTS_LIMIT}.")
    xe, ye = (f"CAST({quote_ident(c)} AS DOUBLE)" for c in (x, y))
    pairs = (
        f"SELECT {xe} AS px, {ye} AS py FROM read_parquet({quote_literal(str(path))}) "
        f"WHERE isfinite({xe}) AND isfinite({ye})"
    )
    with ctx.connect() as con:
        row = con.execute(f"SELECT count(*) FROM ({pairs})").fetchone()
        n_pairs = int(row[0]) if row else 0
        sampled = n_pairs > max_points
        if sampled:
            con.execute("SET threads = 1")
            sql = (
                f"SELECT px, py FROM ({pairs}) "
                f"USING SAMPLE reservoir({max_points} ROWS) REPEATABLE ({seed})"
            )
        else:
            sql = pairs
        points = [(float(a), float(b)) for a, b in con.execute(sql).fetchall()]
    return ScatterResult(
        x=x,
        y=y,
        n_pairs=n_pairs,
        points=points,
        sampled=sampled,
        sampling_method="reservoir (REPEATABLE, single-threaded)" if sampled else None,
        sample_seed=seed if sampled else None,
        max_points=max_points,
    )

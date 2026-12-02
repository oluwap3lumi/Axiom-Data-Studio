"""Loading model inputs from immutable snapshots and target-free feature screening.

Columns are read through DuckDB in file order (``file_row_number`` is kept as the row
identity for predictions and split manifests). Numeric features become float64 with NaN for
NULL/NaN/±inf (all imputed inside the pipeline and counted); categorical features become
strings (``CAST(... AS VARCHAR)``) with NaN for NULL. Nothing is silently coerced: a feature
whose type cannot be used is rejected with an explanation.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axiom_engine.contracts.ml import ExcludedFeature, FeatureRef, FeatureSpec
from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    DatasetSchema,
    LogicalType,
    quote_ident,
    quote_literal,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.core import column_schema, require_stats

MAX_ML_ROWS = 5_000_000
MAX_ML_CELLS = 50_000_000
TEMPORAL = {LogicalType.DATE, LogicalType.TIMESTAMP, LogicalType.TIMESTAMP_TZ}
_ID_NAME = re.compile(r"(^|_)(id|uuid|guid|key|code)$|^(id|uuid|guid)", re.IGNORECASE)


@dataclass
class ModelData:
    """Loaded columns. ``frame`` is a pandas DataFrame of features (raw, unprocessed)."""

    n_rows: int
    row_number: Any  # int64 ndarray (file row number)
    frame: Any  # pandas.DataFrame
    features: list[FeatureSpec]
    target: Any | None = None  # float64 (regression) or object (labels) ndarray
    target_null: Any | None = None
    group: Any | None = None  # object ndarray
    time_key: Any | None = None  # float64 sortable key
    time_text: Any | None = None  # object ndarray (ISO text for reports)
    nonfinite: dict[str, int] = field(default_factory=dict)


def resolve_features(schema: DatasetSchema, refs: Sequence[FeatureRef]) -> list[FeatureSpec]:
    seen: set[str] = set()
    out: list[FeatureSpec] = []
    for ref in refs:
        if ref.column in seen:
            raise EngineError(
                "duplicate_feature", f"'{ref.column}' is listed twice.", {"column": ref.column}
            )
        seen.add(ref.column)
        col = column_schema(schema, ref.column)
        if col.logical_type in TEMPORAL:
            raise EngineError(
                "unsupported_feature_type",
                f"'{ref.column}' is a {col.logical_type.value}; dates are not used directly as "
                "features. Derive explicit numeric features (e.g. month, days since an event) "
                "in a workflow first, or use it as the time column of a time split.",
                {"column": ref.column},
            )
        numeric = col.logical_type in NUMERIC_TYPES
        if ref.kind == "numeric" and not numeric:
            raise EngineError(
                "invalid_variable",
                f"'{ref.column}' is {col.logical_type.value}; it cannot be used as numeric.",
                {"column": ref.column},
            )
        kind = (
            "numeric"
            if (ref.kind == "numeric" or (ref.kind == "auto" and numeric))
            else ("categorical")
        )
        out.append(FeatureSpec(column=ref.column, kind=kind, logical_type=col.logical_type.value))
    return out


def load_model_data(
    path: Path,
    schema: DatasetSchema,
    features: list[FeatureSpec],
    ctx: ExecutionContext,
    *,
    target: str | None = None,
    target_kind: str | None = None,
    group_column: str | None = None,
    time_column: str | None = None,
) -> ModelData:
    require_stats()
    import numpy as np  # noqa: PLC0415
    import pandas as pd  # noqa: PLC0415

    lit = quote_literal(str(path))
    with ctx.connect() as con:
        row = con.execute(f"SELECT count(*) FROM read_parquet({lit})").fetchone()
        n = int(row[0]) if row else 0
        if n > MAX_ML_ROWS or n * max(len(features), 1) > MAX_ML_CELLS:
            raise EngineError(
                "too_many_rows",
                f"The input has {n:,} rows × {len(features)} features; model training is "
                f"limited to {MAX_ML_ROWS:,} rows and {MAX_ML_CELLS:,} cells. Filter, "
                "aggregate or sample explicitly in a workflow first (no silent sampling).",
            )

        def fetch(expr: str) -> Any:
            ctx.check_cancelled()
            sql = (
                f"SELECT {expr} AS v FROM read_parquet({lit}, file_row_number=true) "
                "ORDER BY file_row_number"
            )
            return con.execute(sql).fetchnumpy()["v"]

        def numeric(name: str) -> tuple[Any, Any, int]:
            arr = fetch(f"CAST({quote_ident(name)} AS DOUBLE)")
            null = np.ma.getmaskarray(arr).copy()
            values = np.asarray(np.ma.getdata(arr), dtype=np.float64).copy()
            values[null] = np.nan
            bad = ~null & ~np.isfinite(values)
            values[bad] = np.nan
            return values, null | bad, int(bad.sum())

        def text(name: str) -> Any:
            arr = fetch(f"CAST({quote_ident(name)} AS VARCHAR)")
            mask = np.ma.getmaskarray(arr)
            data = np.asarray(np.ma.getdata(arr), dtype=object).copy()
            data[mask] = np.nan
            data[np.fromiter((v is None for v in data), dtype=bool, count=len(data))] = np.nan
            return data

        rown = np.asarray(fetch("file_row_number"), dtype=np.int64)
        cols: dict[str, Any] = {}
        nonfinite: dict[str, int] = {}
        for f in features:
            if f.kind == "numeric":
                values, _, bad = numeric(f.column)
                cols[f.column] = pd.Series(values, dtype="float64")
                if bad:
                    nonfinite[f.column] = bad
            else:
                cols[f.column] = pd.Series(text(f.column), dtype=object)
        out = ModelData(
            n_rows=n,
            row_number=rown,
            frame=pd.DataFrame(cols),
            features=features,
            nonfinite=nonfinite,
        )
        if target is not None:
            tcol = column_schema(schema, target)
            if target_kind == "regression":
                if tcol.logical_type not in NUMERIC_TYPES:
                    raise EngineError(
                        "invalid_target",
                        f"Regression needs a numeric target; '{target}' is "
                        f"{tcol.logical_type.value}.",
                        {"column": target},
                    )
                values, null, _ = numeric(target)
                out.target, out.target_null = values, null
            else:
                if tcol.logical_type in {LogicalType.FLOAT}:
                    raise EngineError(
                        "invalid_target",
                        f"'{target}' is a continuous float column; classification needs class "
                        "labels. Use regression, or derive explicit classes first.",
                        {"column": target},
                    )
                labels = text(target)
                out.target = labels
                out.target_null = np.fromiter(
                    (not isinstance(v, str) for v in labels), dtype=bool, count=len(labels)
                )
        if group_column is not None:
            column_schema(schema, group_column)
            out.group = text(group_column)
        if time_column is not None:
            tc = column_schema(schema, time_column)
            q = quote_ident(time_column)
            if tc.logical_type in TEMPORAL:
                key = fetch(f"CAST(epoch_us(CAST({q} AS TIMESTAMP)) AS DOUBLE)")
            elif tc.logical_type in NUMERIC_TYPES:
                key = fetch(f"CAST({q} AS DOUBLE)")
            else:
                raise EngineError(
                    "invalid_time_column",
                    f"'{time_column}' must be a date, timestamp or numeric column.",
                    {"column": time_column},
                )
            null = np.ma.getmaskarray(key)
            kv = np.asarray(np.ma.getdata(key), dtype=np.float64).copy()
            kv[null] = np.nan
            out.time_key = kv
            out.time_text = text(time_column)
    return out


def screen_features(
    data: ModelData, keep_flagged: Sequence[str]
) -> tuple[list[FeatureSpec], list[ExcludedFeature]]:
    """Target-free structural screening on all rows: constant columns and identifier-like
    columns are excluded (reported). Identifier exclusion can be overridden explicitly."""
    import numpy as np  # noqa: PLC0415

    keep = set(keep_flagged)
    kept: list[FeatureSpec] = []
    excluded: list[ExcludedFeature] = []
    for f in data.features:
        s = data.frame[f.column]
        non_null = s.dropna()
        n_valid = len(non_null)
        distinct = int(non_null.nunique())
        if n_valid == 0:
            excluded.append(
                ExcludedFeature(
                    column=f.column, code="all_missing", reason="Every value is missing."
                )
            )
            continue
        if distinct <= 1:
            excluded.append(
                ExcludedFeature(
                    column=f.column,
                    code="constant",
                    reason="Only one distinct value; it carries no information.",
                )
            )
            continue
        ratio = distinct / n_valid
        reason: str | None = None
        if f.kind == "categorical" and n_valid >= 20 and ratio >= 0.9:
            reason = f"{distinct:,} distinct values in {n_valid:,} rows ({ratio:.0%}); behaves like an identifier."
        elif f.kind == "numeric" and n_valid >= 20 and ratio == 1.0:
            v = non_null.to_numpy()
            d = np.diff(v)
            if (np.all(d > 0) or np.all(d < 0)) and np.allclose(d, d[0]):
                reason = (
                    "Unique, evenly spaced and monotonic in file order; looks like a row number."
                )
            elif _ID_NAME.search(f.column) and np.all(v == np.round(v)):
                reason = "Unique integers with an identifier-like name."
        if reason and f.column not in keep:
            excluded.append(
                ExcludedFeature(
                    column=f.column,
                    code="identifier_like",
                    reason=reason
                    + " Excluded; confirm it in keep_flagged if it is a real feature.",
                )
            )
            continue
        kept.append(f)
    if not kept:
        raise EngineError(
            "no_usable_features",
            "No usable features remain after screening: "
            + "; ".join(f"{e.column}: {e.reason}" for e in excluded),
        )
    return kept, excluded

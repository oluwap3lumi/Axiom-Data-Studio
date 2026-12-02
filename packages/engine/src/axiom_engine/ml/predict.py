"""Scoring a dataset version with a stored (verified) model bundle.

Inference validates the feature schema before scoring:
* every training feature must exist (``missing_features`` otherwise — never filled in);
* numeric features must still be numeric; categorical features are read as text (a type
  change, e.g. integer codes now stored as strings, is reported);
* missing values are imputed by the fitted pipeline (counted per feature);
* categories not seen in training are counted per feature (encoded as unseen/infrequent).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom_engine.contracts.ml import FeatureSpec, PredictionReport
from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    ColumnSchema,
    DatasetSchema,
    logical_from_duckdb,
    quote_ident,
    quote_literal,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ml.data import TEMPORAL, load_model_data
from axiom_engine.ml.train import single_thread_predict

MAX_KEEP_COLUMNS = 20


def validate_inputs(
    bundle: dict[str, Any], schema: DatasetSchema
) -> tuple[list[FeatureSpec], list[str]]:
    features = [FeatureSpec.model_validate(f) for f in bundle["features"]]
    by_name = {c.name: c for c in schema.columns}
    missing = [f.column for f in features if f.column not in by_name]
    if missing:
        raise EngineError(
            "missing_features",
            f"The dataset lacks features the model was trained on: {missing}.",
            {"missing": missing},
        )
    changes: list[str] = []
    for f in features:
        col = by_name[f.column]
        if col.logical_type in TEMPORAL:
            raise EngineError(
                "feature_type_mismatch",
                f"'{f.column}' is now a {col.logical_type.value}; the model expects {f.kind}.",
                {"column": f.column},
            )
        if f.kind == "numeric" and col.logical_type not in NUMERIC_TYPES:
            raise EngineError(
                "feature_type_mismatch",
                f"'{f.column}' was numeric in training but is {col.logical_type.value} here.",
                {"column": f.column},
            )
        if col.logical_type.value != f.logical_type:
            changes.append(
                f"{f.column}: {f.logical_type} in training, {col.logical_type.value} here"
            )
    return features, changes


def predict_dataset(
    bundle: dict[str, Any],
    path: Path,
    schema: DatasetSchema,
    ctx: ExecutionContext,
    *,
    keep_columns: list[str] | None = None,
) -> tuple[Any, PredictionReport]:
    import numpy as np  # noqa: PLC0415
    import pandas as pd  # noqa: PLC0415

    if bundle["task"] not in {"regression", "classification", "clustering"}:
        raise EngineError("unsupported_task", "This model type cannot score a dataset.")
    features, changes = validate_inputs(bundle, schema)
    keep = list(dict.fromkeys(keep_columns or []))
    if len(keep) > MAX_KEEP_COLUMNS:
        raise EngineError("invalid_config", f"At most {MAX_KEEP_COLUMNS} pass-through columns.")
    names = {c.name for c in schema.columns}
    for k in keep:
        if k not in names:
            raise EngineError("unknown_column", f"Column '{k}' does not exist.", {"column": k})
        if k in {"row_number", "prediction", "cluster"} or k.startswith("p_"):
            raise EngineError(
                "invalid_config",
                f"'{k}' clashes with a prediction output column; it cannot be passed through.",
                {"column": k},
            )
    data = load_model_data(path, schema, features, ctx)
    X = data.frame
    missing = {f.column: int(X[f.column].isna().sum()) for f in features}
    unknown: dict[str, int] = {}
    for col, cats in bundle.get("categories", {}).items():
        known = set(cats)
        s = X[col]
        unknown[col] = int(sum(1 for v in s if isinstance(v, str) and v not in known))
    ctx.check_cancelled()
    pipe = bundle["pipeline"]
    single_thread_predict(pipe)
    out: dict[str, Any] = {"row_number": data.row_number}
    task = bundle["task"]
    if task == "regression":
        out["prediction"] = np.asarray(pipe.predict(X), dtype=float)
    elif task == "clustering":
        out["cluster"] = np.asarray(pipe.predict(X), dtype=np.int64)
    else:
        classes: list[str] = bundle["classes"]
        raw = pipe.predict_proba(X)
        proba = np.zeros((len(X), len(classes)))
        for j, c in enumerate(str(c) for c in pipe.classes_):
            proba[:, classes.index(c)] = raw[:, j]
        positive = bundle.get("positive_class")
        if positive is not None:
            pi = classes.index(positive)
            pred = np.where(proba[:, pi] >= bundle["threshold"], positive, classes[1 - pi])
        else:
            pred = np.asarray(classes, dtype=object)[np.argmax(proba, axis=1)]
        out["prediction"] = pred.astype(str)
        for j, c in enumerate(classes):
            out[f"p_{c}"[:120]] = proba[:, j]
    frame = pd.DataFrame(out)
    warnings = []
    if any(unknown.values()):
        warnings.append(
            "Some categorical values were not seen in training: "
            + ", ".join(f"{k} ({v:,} rows)" for k, v in unknown.items() if v)
            + ". The model treats them as unseen/infrequent; predictions for those rows are less reliable."
        )
    if any(missing.values()):
        warnings.append("Missing feature values were imputed with training statistics.")
    report = PredictionReport(
        n_rows=data.n_rows,
        n_scored=len(frame),
        output_columns=[str(c) for c in frame.columns],
        missing_values=missing,
        unknown_categories=unknown,
        type_changes=changes,
        warnings=warnings,
    )
    return frame, report


def write_predictions(
    frame: Any,
    out: Path,
    ctx: ExecutionContext,
    *,
    source: Path | None = None,
    keep_columns: list[str] | None = None,
) -> int:
    """Write predictions to Parquet. Pass-through columns are joined from the source
    snapshot on the file row number in DuckDB, so they keep their exact native types."""
    with ctx.connect() as con:
        con.register("pred", frame)
        if source is not None and keep_columns:
            cols = ", ".join(f"s.{quote_ident(k)}" for k in keep_columns)
            src = quote_literal(str(source))
            sql = (
                f"SELECT p.row_number, {cols}, p.* EXCLUDE (row_number) FROM pred p "
                f"JOIN (SELECT *, file_row_number AS __rn FROM read_parquet({src}, "
                "file_row_number=true)) s ON s.__rn = p.row_number ORDER BY p.row_number"
            )
        elif "row_number" in frame.columns:
            sql = "SELECT * FROM pred ORDER BY row_number"
        else:
            sql = "SELECT * FROM pred"
        con.execute(f"COPY ({sql}) TO {quote_literal(str(out))} (FORMAT parquet)").fetchall()
        rows = con.execute(
            f"SELECT count(*) FROM read_parquet({quote_literal(str(out))})"
        ).fetchall()
    return int(rows[0][0])


def parquet_schema(path: Path, ctx: ExecutionContext) -> DatasetSchema:
    """Logical schema of a Parquet file written by the engine (prediction outputs)."""
    with ctx.connect() as con:
        rows = con.execute(
            f"DESCRIBE SELECT * FROM read_parquet({quote_literal(str(path))})"
        ).fetchall()
    cols = []
    for name, type_name, *_ in rows:
        logical, precision, scale = logical_from_duckdb(str(type_name))
        cols.append(
            ColumnSchema(name=str(name), logical_type=logical, precision=precision, scale=scale)
        )
    return DatasetSchema(columns=cols)

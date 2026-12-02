"""Synthetic fixtures for predictive analytics tests (seeded; known generating processes)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import numpy as np

from axiom_engine.contracts.ml import ModelEnvelope
from axiom_engine.contracts.schema import DatasetSchema, LogicalType
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ml.core import run_training
from axiom_engine.ml.train import TrainOutput
from tests.stats.helpers import write_table

F, S, D = LogicalType.FLOAT, LogicalType.STRING, LogicalType.DATE
I = LogicalType.INTEGER  # noqa: E741 - short type alias in fixtures
TRUE_COEF = {"x1": 2.0, "x2": -1.5}
CAT_EFFECT = {"a": 0.0, "b": 1.0, "c": -2.0}
NOISE_SD = 0.5


def regression_data(
    tmp: Path, n: int = 600, seed: int = 1, **extra: Any
) -> tuple[Path, DatasetSchema]:
    rng = np.random.default_rng(seed)
    x1 = rng.normal(0, 1, n)
    x2 = rng.normal(5, 2, n)
    cat = rng.choice(list(CAT_EFFECT), n)
    y = (
        3
        + 2.0 * x1
        - 1.5 * x2
        + np.array([CAT_EFFECT[c] for c in cat])
        + rng.normal(0, NOISE_SD, n)
    )
    cols: dict[str, tuple[LogicalType, list[Any]]] = {
        "row_id": (I, list(range(1000, 1000 + n))),
        "x1": (F, x1.tolist()),
        "x2": (F, x2.tolist()),
        "cat": (S, cat.tolist()),
        "y": (F, y.tolist()),
    }
    for k, v in extra.items():
        cols[k] = v(y, rng) if callable(v) else v
    return write_table(tmp / "reg.parquet", cols)


def classification_data(
    tmp: Path, n: int = 800, seed: int = 2, labels: tuple[str, str] = ("no", "yes")
) -> tuple[Path, DatasetSchema]:
    rng = np.random.default_rng(seed)
    x1 = rng.normal(0, 1, n)
    x2 = rng.normal(0, 1, n)
    seg = rng.choice(["s1", "s2"], n)
    logit = -0.5 + 2.0 * x1 - 1.0 * x2 + np.where(seg == "s2", 1.0, 0.0)
    event = rng.random(n) < 1 / (1 + np.exp(-logit))
    return write_table(
        tmp / "clf.parquet",
        {
            "x1": (F, x1.tolist()),
            "x2": (F, x2.tolist()),
            "seg": (S, seg.tolist()),
            "label": (S, [labels[1] if e else labels[0] for e in event]),
        },
    )


def train(
    tmp: Path, path: Path, schema: DatasetSchema, config: dict[str, Any]
) -> tuple[ModelEnvelope, TrainOutput]:
    return run_training(
        path,
        schema,
        config,
        ExecutionContext(tmp / "ctx"),
        dataset_version_id=None,
        artifact_digest="sha256:test",
    )


def metric(ms: list[Any], name: str) -> Any:
    return next(m for m in ms if m.name == name)


def selected(env: ModelEnvelope) -> Any:
    return next(c for c in env.result.candidates if c.selected)


def candidate(env: ModelEnvelope, model_id: str) -> Any:
    return next(c for c in env.result.candidates if c.model_id == model_id)


def table(env: ModelEnvelope, name: str) -> list[dict[str, Any]]:
    t = next(t for t in env.result.tables if t.name == name)
    return [dict(zip(t.columns, r, strict=True)) for r in t.rows]


def monthly(start: dt.date, n: int) -> list[dt.date]:
    out = []
    y, m = start.year, start.month
    for _ in range(n):
        out.append(dt.date(y, m, 1))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out

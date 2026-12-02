"""Benchmark P4 training on deterministic synthetic data (engine path, fresh process each).

Usage: uv run python scripts/benchmark_ml.py [--scenario NAME ...] [--threads 4]

Times ``run_training`` (load + screening + split + CV + fit + held-out evaluation +
explainability + envelope), plus process peak memory. Synthetic inputs only.
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

NUM10 = ", ".join(f"random() * 10 AS x{i}" for i in range(10))
LIN = " + ".join(f"{(i % 3) - 1} * x{i}" for i in range(10))
FEATS = [{"column": f"x{i}"} for i in range(10)]
SCENARIOS: dict[str, tuple[int, str, dict[str, Any]]] = {
    "regression_100k_10num_1cat_linear_rf": (
        100_000,
        f"{NUM10}, 'k' || CAST(floor(random() * 8) AS INTEGER) AS k || OUTER || {LIN} + random() AS y",
        {
            "task": "regression",
            "target": "y",
            "features": [*FEATS, {"column": "k"}],
            "models": ["baseline", "linear", "random_forest"],
        },
    ),
    "regression_100k_10num_1cat_linear_gb": (
        100_000,
        f"{NUM10}, 'k' || CAST(floor(random() * 8) AS INTEGER) AS k || OUTER || {LIN} + random() AS y",
        {
            "task": "regression",
            "target": "y",
            "features": [*FEATS, {"column": "k"}],
            "models": ["baseline", "linear", "gradient_boosting"],
        },
    ),
    "regression_1m_10num_gb": (
        1_000_000,
        f"{NUM10} || OUTER || {LIN} + random() AS y",
        {
            "task": "regression",
            "target": "y",
            "features": FEATS,
            "models": ["baseline", "gradient_boosting"],
        },
    ),
    "classification_200k_10num_logistic_gb": (
        200_000,
        f"{NUM10} || OUTER || CASE WHEN {LIN} + 3 * random() > 1 THEN 'yes' ELSE 'no' END AS label",
        {
            "task": "classification",
            "target": "label",
            "features": FEATS,
            "models": ["baseline", "logistic", "gradient_boosting"],
            "split": {"strategy": "stratified"},
        },
    ),
    "regression_1m_10num_linear": (
        1_000_000,
        f"{NUM10} || OUTER || {LIN} + random() AS y",
        {"task": "regression", "target": "y", "features": FEATS, "models": ["baseline", "linear"]},
    ),
    "classification_200k_10num_logistic_rf": (
        200_000,
        f"{NUM10} || OUTER || CASE WHEN {LIN} + 3 * random() > 1 THEN 'yes' ELSE 'no' END AS label",
        {
            "task": "classification",
            "target": "label",
            "features": FEATS,
            "models": ["baseline", "logistic", "random_forest"],
            "split": {"strategy": "stratified"},
        },
    ),
    "classification_50k_grid_tuning": (
        50_000,
        f"{NUM10} || OUTER || CASE WHEN {LIN} + 3 * random() > 1 THEN 'yes' ELSE 'no' END AS label",
        {
            "task": "classification",
            "target": "label",
            "features": FEATS,
            "models": ["baseline", "logistic"],
            "tuning": "grid",
        },
    ),
    "clustering_100k_5num_k2_8": (
        100_000,
        ", ".join(f"random() * 10 + CAST(range % 3 AS DOUBLE) * 20 AS c{i}" for i in range(5)),
        {"task": "clustering", "features": [{"column": f"c{i}"} for i in range(5)]},
    ),
    "forecast_daily_3y_ets_arima": (
        1_095,
        "DATE '2022-01-01' + CAST(range AS INTEGER) AS day, 100 + 10 * sin(range * 2 * pi() / 7) + random() AS v",
        {
            "task": "forecast",
            "time_column": "day",
            "value_column": "v",
            "horizon": 28,
            "models": ["naive", "seasonal_naive", "ets", "arima"],
        },
    ),
}


def child(name: str, threads: int) -> dict[str, Any]:
    import duckdb
    from benchmark import peak_rss_bytes

    from axiom_cli.main import infer_schema
    from axiom_engine.execution.context import ExecutionContext, ResourceLimits
    from axiom_engine.ml.core import run_training

    rows, select, config = SCENARIOS[name]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "data.parquet"
        con = duckdb.connect(config={"threads": 1})
        con.execute("SELECT setseed(0.42)")
        inner, _, outer = select.partition(" || OUTER || ")
        sql = f"SELECT {inner} FROM range({rows})"
        if outer:  # derived columns reference the random inputs through a subquery
            sql = f"SELECT *, {outer} FROM ({sql})"
        con.execute(f"COPY ({sql}) TO '{path.as_posix()}' (FORMAT parquet)")
        con.close()
        schema = infer_schema(path)
        ctx = ExecutionContext(Path(tmp) / "ctx", ResourceLimits(threads=threads))
        started = time.perf_counter()
        env, _ = run_training(
            path, schema, config, ctx, dataset_version_id=None, artifact_digest="sha256:bench"
        )
        wall = time.perf_counter() - started
        r = env.result
        sel = next(c for c in r.candidates if c.selected)
        prim = next((m for m in sel.test if m.name == r.primary_metric), None)
        return {
            "scenario": name,
            "rows": rows,
            "seconds": round(wall, 2),
            "peak_rss_mib": round(peak_rss_bytes() / 2**20, 1),
            "status": env.status.value,
            "selected": r.selected_model,
            "primary": r.primary_metric,
            "value": None if prim is None or prim.value is None else round(prim.value, 4),
        }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", action="append", choices=sorted(SCENARIOS))
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--child")
    args = ap.parse_args()
    if args.child:
        print(json.dumps(child(args.child, args.threads)))
        return
    import os

    print(
        json.dumps(
            {
                "machine": platform.processor() or platform.machine(),
                "cpus": os.cpu_count(),
                "python": platform.python_version(),
                "os": platform.platform(),
            }
        )
    )
    for name in args.scenario or list(SCENARIOS):
        out = subprocess.run(  # noqa: S603 - fixed argv, this script
            [sys.executable, __file__, "--child", name, "--threads", str(args.threads)],
            capture_output=True,
            text=True,
            check=False,
            cwd=ROOT,
        )
        line = out.stdout.strip().splitlines()[-1] if out.stdout.strip() else ""
        print(
            line
            if out.returncode == 0
            else json.dumps({"scenario": name, "error": out.stderr.strip().splitlines()[-3:]})
        )
        sys.stdout.flush()


if __name__ == "__main__":
    main()

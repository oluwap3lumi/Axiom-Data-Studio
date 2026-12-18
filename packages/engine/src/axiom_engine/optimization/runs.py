"""One entry point for decision runs (runner job ``decision.run`` and the CLI)."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from axiom_engine.contracts.optimization import (
    DecisionRunConfig,
    DecisionRunEnvelope,
    ModelRevisionRef,
    OptimizationModel,
)
from axiom_engine.environment import environment_fingerprint, environment_hash, package_version
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.optimization.solver import apply_changes, solve, sweep
from axiom_engine.optimization.uncertainty import run as run_monte_carlo


def model_sha256(model: OptimizationModel) -> str:
    canon = json.dumps(
        model.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return "sha256:" + hashlib.sha256(canon.encode("utf-8")).hexdigest()


def execute(
    model: OptimizationModel,
    config: DecisionRunConfig,
    ctx: ExecutionContext | None = None,
    *,
    model_id: str | None = None,
    revision: int | None = None,
    run_id: str | None = None,
) -> DecisionRunEnvelope:
    started = time.perf_counter()
    out: dict[str, Any] = {}
    status: str
    if config.kind == "solve":
        r = solve(model, config.options)
        out["solve"], status = r, r.status
    elif config.kind == "sweep":
        if config.sweep is None:  # guaranteed by DecisionRunConfig validation
            raise EngineError("invalid_config", "Missing sweep settings.")
        pts = sweep(model, config.sweep.axis, config.sweep.values, config.options)
        out["sweep"] = pts
        status = (
            "completed"
            if any(p["status"] in {"optimal", "feasible"} for p in pts)
            else "no_feasible_point"
        )
    elif config.kind == "scenarios":
        if config.scenarios is None:  # guaranteed by DecisionRunConfig validation
            raise EngineError("invalid_config", "Missing scenarios settings.")
        rows: list[dict[str, Any]] = []
        for sc in [None, *config.scenarios]:
            if ctx is not None:
                ctx.check_cancelled()
            m = model if sc is None else apply_changes(model, sc.changes)
            r = solve(m, config.options)
            rows.append(
                {
                    "name": "base" if sc is None else sc.name,
                    "note": "" if sc is None else sc.note,
                    "changes": []
                    if sc is None
                    else [c.model_dump(mode="json") for c in sc.changes],
                    "result": r.model_dump(mode="json"),
                }
            )
        out["scenarios"], status = rows, "completed"
    else:
        if config.monte_carlo is None:  # guaranteed by DecisionRunConfig validation
            raise EngineError("invalid_config", "Missing monte_carlo settings.")
        out["monte_carlo"] = run_monte_carlo(model, config.monte_carlo, config.options, ctx)
        status = "completed"
    env = environment_fingerprint() | {
        "lib:scipy": package_version("scipy"),
        "lib:numpy": package_version("numpy"),
    }
    return DecisionRunEnvelope(
        kind=config.kind,
        model=ModelRevisionRef(model_id=model_id, revision=revision, sha256=model_sha256(model)),
        config=config,
        status=status,
        environment=env,
        environment_hash=environment_hash(env),
        run_id=run_id,
        duration_ms=int((time.perf_counter() - started) * 1000),
        **out,
    )

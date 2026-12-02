"""One training entry point shared by the runner job, the CLI and tests.

``run_training`` parses the discriminated configuration, dispatches to the task trainer and
wraps the result in a :class:`ModelEnvelope` with inputs, parameters, seeds, environment and
library versions. Persisting the model bundle and prediction artifacts is the caller's job.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from axiom_engine.contracts.envelope import (
    InputRef,
    MethodRef,
    Population,
    Provenance,
    SemanticStatus,
)
from axiom_engine.contracts.ml import (
    ClusteringConfig,
    ForecastConfig,
    ModelEnvelope,
    SupervisedConfig,
    TrainingConfig,
)
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.environment import environment_fingerprint, environment_hash, package_version
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ml.train import TrainOutput

ENGINE_VERSION = 1
_ADAPTER: TypeAdapter[Any] = TypeAdapter(TrainingConfig)


def require_ml() -> None:
    try:
        import sklearn  # noqa: F401, PLC0415 - availability probe
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise EngineError(
            "ml_extra_missing", "Predictive analytics needs the 'ml' extra: axiom-engine[ml]."
        ) from exc


def parse_training_config(
    raw: dict[str, Any],
) -> SupervisedConfig | ClusteringConfig | ForecastConfig:
    try:
        return _ADAPTER.validate_python(raw)  # type: ignore[no-any-return]
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        raise EngineError(
            "invalid_config", f"Invalid configuration: {first.get('msg')}", {"field": loc}
        ) from exc


def ml_library_versions() -> dict[str, str]:
    return {
        p: package_version(p)
        for p in ("scikit-learn", "numpy", "scipy", "statsmodels", "pandas", "duckdb")
    }


def validate_training(schema: DatasetSchema, cfg: Any) -> None:
    """Cheap schema-level checks before queueing (columns exist, types fit)."""
    from axiom_engine.ml.data import resolve_features  # noqa: PLC0415
    from axiom_engine.ml.models import resolve_models  # noqa: PLC0415
    from axiom_engine.stats.core import column_schema  # noqa: PLC0415

    if isinstance(cfg, ForecastConfig):
        column_schema(schema, cfg.time_column)
        column_schema(schema, cfg.value_column)
        return
    resolve_features(schema, cfg.features)
    if isinstance(cfg, SupervisedConfig):
        column_schema(schema, cfg.target)
        resolve_models(cfg.task, cfg.models)
        for c in (cfg.split.group_column, cfg.split.time_column):
            if c:
                column_schema(schema, c)


def run_training(
    path: Path,
    schema: DatasetSchema,
    raw_config: dict[str, Any],
    ctx: ExecutionContext,
    *,
    dataset_version_id: str | None,
    artifact_digest: str,
    run_id: str | None = None,
) -> tuple[ModelEnvelope, TrainOutput]:
    require_ml()
    cfg = parse_training_config(raw_config)
    validate_training(schema, cfg)
    started = time.perf_counter()
    out: TrainOutput
    if isinstance(cfg, SupervisedConfig):
        from axiom_engine.ml.train import train_supervised  # noqa: PLC0415

        out = train_supervised(path, schema, cfg, ctx)
    elif isinstance(cfg, ClusteringConfig):
        from axiom_engine.ml.train import train_clustering  # noqa: PLC0415

        out = train_clustering(path, schema, cfg, ctx)
    else:
        from axiom_engine.ml.forecast import train_forecast  # noqa: PLC0415

        out = train_forecast(path, schema, cfg, ctx)
    out.result.duration_ms = int((time.perf_counter() - started) * 1000)
    libs = ml_library_versions()
    env = environment_fingerprint() | {f"lib:{k}": v for k, v in libs.items()}
    out.result.model_card.environment = libs | {"python": env["python"]}
    status = SemanticStatus.SUCCEEDED
    if any(c.finding in {"evidence_against", "violated"} for c in out.result.checks):
        status = SemanticStatus.ASSUMPTION_WARNING
    envelope = ModelEnvelope(
        method=MethodRef(
            id=f"ml.{cfg.task}",
            version=ENGINE_VERSION,
            library="scikit-learn" if cfg.task != "forecast" else "statsmodels",
            library_version=", ".join(f"{k} {v}" for k, v in libs.items()),
        ),
        status=status,
        inputs=[InputRef(dataset_version_id=dataset_version_id, artifact_digest=artifact_digest)],
        parameters=cfg.model_dump(mode="json"),
        population=Population(
            n_total=out.n_rows,
            n_used=out.n_used,
            n_excluded=out.n_rows - out.n_used,
            exact=True,
            sample_seed=out.seed,
        ),
        warnings=out.warnings,
        assumptions=[],
        limitations=out.result.model_card.limitations,
        provenance=Provenance(
            seed=out.seed, environment_hash=environment_hash(env), environment=env, run_id=run_id
        ),
        result=out.result,
    )
    return envelope, out

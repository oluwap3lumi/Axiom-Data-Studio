"""Job handlers. Each executes shared engine code and commits results atomically.

Commit protocol: engine writes outputs into a private staging dir -> files are moved into
the content-addressed blob store (atomic rename) -> one metadata transaction records
artifacts/versions. Incomplete outputs are never visible as successful results; orphaned
blobs after a crash are harmless (content-addressed) and reconcilable later.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from axiom_api import jobs as jobq
from axiom_api.persistence.db import new_id, session_scope, utcnow
from axiom_api.persistence.models import (
    AnalysisResult,
    Artifact,
    Dataset,
    DatasetVersion,
    DecisionModel,
    DecisionModelRevision,
    DecisionRun,
    Job,
    LineageEdge,
    ModelPrediction,
    ModelVersion,
    NodeRun,
    ProfileReport,
    QualityReportRecord,
    Upload,
)
from axiom_api.services.catalog import add_artifact, name_key
from axiom_api.services.workflows import DbNodeCache, DbResolver, artifact_for_ref, schema_lookup
from axiom_api.settings import Settings
from axiom_engine.contracts.ingestion import ImportOptions
from axiom_engine.contracts.profile import ProfileConfig
from axiom_engine.contracts.quality import QualityConfig
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.workflow import NodeRunRecord, NodeRunStatus, WorkflowGraph
from axiom_engine.errors import EngineError, OperationCancelledError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.execution.executor import ExecutionHooks, execute_graph
from axiom_engine.execution.planner import plan_graph
from axiom_engine.ingestion.service import import_source
from axiom_engine.nodes import builtin_registry
from axiom_engine.profiling.basic import profile_parquet
from axiom_engine.quality.basic import check_quality
from axiom_engine.reporting.exports import profile_csv, profile_html, quality_csv
from axiom_engine.storage.local import LocalArtifactStore

PARQUET = "application/vnd.apache.parquet"
MEDIA = {"json": "application/json", "csv": "text/csv", "html": "text/html"}


@dataclass
class JobContext:
    job_id: str
    run_id: str
    project_id: str
    payload: dict[str, Any]
    sessions: sessionmaker[Session]
    store: LocalArtifactStore
    exec_ctx: ExecutionContext
    # Connector jobs only: the decrypted secret of the job's connection (P8.4).
    secret: str | None = field(default=None, repr=False)
    settings: Settings | None = field(default=None, repr=False)


Handler = Callable[[JobContext], dict[str, Any]]


def _artifact(session: Session, artifact_id: str, project_id: str) -> Artifact:
    artifact = session.get(Artifact, artifact_id)
    if artifact is None or artifact.project_id != project_id:
        raise EngineError("artifact_missing", "An input artifact is missing.")
    return artifact


def handle_import(ctx: JobContext) -> dict[str, Any]:
    options = ImportOptions.model_validate(ctx.payload["options"])
    with session_scope(ctx.sessions) as s:
        upload = s.get(Upload, ctx.payload["upload_id"])
        if upload is None or upload.project_id != ctx.project_id:
            raise EngineError("upload_missing", "The uploaded file no longer exists.")
        raw = _artifact(s, upload.artifact_id, ctx.project_id)
        raw_id, raw_locator = raw.id, raw.locator
    raw_path = ctx.store.resolve(raw_locator)
    out_dir = ctx.exec_ctx.temp_dir / "out"
    outcome, parquet_path, rejects_path = import_source(raw_path, options, out_dir, ctx.exec_ctx)
    ctx.exec_ctx.check_cancelled()
    with session_scope(ctx.sessions) as s:
        if ctx.payload.get("dataset_id"):
            dataset = s.get(Dataset, ctx.payload["dataset_id"])
            if dataset is None or dataset.project_id != ctx.project_id:
                raise EngineError("dataset_missing", "The target dataset no longer exists.")
        else:
            dataset = new_dataset(s, ctx.project_id, str(ctx.payload["dataset_name"]))
        version, profile_job_id = record_version(
            s,
            ctx,
            dataset,
            raw_id=raw_id,
            parquet_path=parquet_path,
            rejects_path=rejects_path,
            outcome=outcome,
            options=options,
            upload_id=ctx.payload["upload_id"],
        )
        return {
            "dataset_id": dataset.id,
            "dataset_version_id": version.id,
            "row_count": outcome.row_count,
            "rejected_line_count": outcome.rejected_line_count,
            "profile_job_id": profile_job_id,
        }


def new_dataset(s: Session, project_id: str, name: str) -> Dataset:
    dataset = Dataset(id=new_id(), project_id=project_id, name=name, name_key=name_key(name))
    s.add(dataset)
    try:
        s.flush()
    except IntegrityError as exc:
        raise EngineError(
            "dataset_name_conflict", "A dataset with this name already exists."
        ) from exc
    return dataset


def record_version(
    s: Session,
    ctx: JobContext,
    dataset: Dataset,
    *,
    raw_id: str,
    parquet_path: Path,
    rejects_path: Path | None,
    outcome: Any,
    options: ImportOptions,
    upload_id: str | None,
) -> tuple[DatasetVersion, str]:
    """Store the normalized snapshot, add the next version and queue its profile."""
    norm = add_artifact(
        s,
        ctx.store,
        project_id=ctx.project_id,
        path=parquet_path,
        kind="normalized_snapshot",
        media_type=PARQUET,
        run_id=ctx.run_id,
    )
    rej = (
        add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=rejects_path,
            kind="import_rejects",
            media_type="application/json",
            run_id=ctx.run_id,
        )
        if rejects_path
        else None
    )
    max_version = s.scalar(
        select(func.max(DatasetVersion.version_number)).where(
            DatasetVersion.dataset_id == dataset.id
        )
    )
    version = DatasetVersion(
        id=new_id(),
        dataset_id=dataset.id,
        version_number=int(max_version or 0) + 1,
        parent_version_id=dataset.latest_version_id,
        upload_id=upload_id,
        raw_artifact_id=raw_id,
        normalized_artifact_id=norm.id,
        rejects_artifact_id=rej.id if rej else None,
        digest=norm.digest,
        schema_json=outcome.dataset_schema.model_dump(mode="json"),
        row_count=outcome.row_count,
        rejected_line_count=outcome.rejected_line_count,
        source_format=options.format.value,
        import_options=options.model_dump(mode="json"),
        warnings=[w.model_dump(mode="json") for w in outcome.warnings],
        import_run_id=ctx.run_id,
    )
    s.add(version)
    s.flush()
    dataset.latest_version_id = version.id
    profile_job = jobq.enqueue(
        s,
        project_id=ctx.project_id,
        kind="dataset.profile",
        payload={"dataset_version_id": version.id, "config": ProfileConfig().model_dump()},
        parameters=ProfileConfig().model_dump(),
        input_manifest={
            "dataset_version_id": version.id,
            "normalized_artifact_id": norm.id,
            "digest": norm.digest,
        },
    )
    return version, profile_job.id


def _load_version(ctx: JobContext) -> tuple[str, str, str, DatasetSchema, str, int, int]:
    """(version_id, locator, digest, schema, dataset_name, version_number, rejected_lines)."""
    with session_scope(ctx.sessions) as s:
        version = s.get(DatasetVersion, ctx.payload["dataset_version_id"])
        if version is None:
            raise EngineError("dataset_version_missing", "The dataset version does not exist.")
        dataset = s.get(Dataset, version.dataset_id)
        if dataset is None or dataset.project_id != ctx.project_id:
            raise EngineError("dataset_missing", "The dataset does not exist.")
        norm = _artifact(s, version.normalized_artifact_id, ctx.project_id)
        return (
            version.id,
            norm.locator,
            norm.digest,
            DatasetSchema.model_validate(version.schema_json),
            dataset.name,
            version.version_number,
            version.rejected_line_count,
        )


def _write(ctx: JobContext, name: str, text: str) -> Path:
    out = ctx.exec_ctx.temp_dir / name
    out.write_text(text, encoding="utf-8")
    return out


def handle_profile(ctx: JobContext) -> dict[str, Any]:
    config = ProfileConfig.model_validate(ctx.payload.get("config") or {})
    version_id, locator, digest, schema, ds_name, version_no, _ = _load_version(ctx)
    path = ctx.store.resolve(locator)
    if not ctx.store.verify(locator, digest):
        raise EngineError("artifact_corrupt", "The snapshot failed checksum verification.")
    envelope = profile_parquet(
        path,
        schema,
        config,
        ctx.exec_ctx,
        dataset_version_id=version_id,
        artifact_digest=digest,
        run_id=ctx.run_id,
    )
    ctx.exec_ctx.check_cancelled()
    files = {
        "json": _write(
            ctx, "profile.json", json.dumps(envelope.model_dump(mode="json"), ensure_ascii=False)
        ),
        "csv": _write(ctx, "profile.csv", profile_csv(envelope)),
        "html": _write(
            ctx,
            "profile.html",
            profile_html(envelope, dataset_name=ds_name, version_number=version_no),
        ),
    }
    with session_scope(ctx.sessions) as s:
        art = {
            k: add_artifact(
                s,
                ctx.store,
                project_id=ctx.project_id,
                path=f,
                kind=f"profile_report_{k}" if k != "json" else "profile_report",
                media_type=MEDIA[k],
                run_id=ctx.run_id,
            )
            for k, f in files.items()
        }
        report = ProfileReport(
            id=new_id(),
            dataset_version_id=version_id,
            run_id=ctx.run_id,
            method_id=envelope.method.id,
            method_version=envelope.method.version,
            config=config.model_dump(),
            exact=envelope.population.exact,
            artifact_id=art["json"].id,
            csv_artifact_id=art["csv"].id,
            html_artifact_id=art["html"].id,
            warnings=[w.model_dump(mode="json") for w in envelope.warnings],
        )
        s.add(report)
        return {"profile_report_id": report.id, "artifact_id": art["json"].id}


def handle_quality(ctx: JobContext) -> dict[str, Any]:
    config = QualityConfig.model_validate(ctx.payload.get("config") or {})
    version_id, locator, digest, schema, _, _, rejected = _load_version(ctx)
    path = ctx.store.resolve(locator)
    if not ctx.store.verify(locator, digest):
        raise EngineError("artifact_corrupt", "The snapshot failed checksum verification.")
    envelope = check_quality(
        path,
        schema,
        config,
        ctx.exec_ctx,
        rejected_line_count=rejected,
        dataset_version_id=version_id,
        artifact_digest=digest,
        run_id=ctx.run_id,
    )
    ctx.exec_ctx.check_cancelled()
    json_file = _write(
        ctx, "quality.json", json.dumps(envelope.model_dump(mode="json"), ensure_ascii=False)
    )
    csv_file = _write(ctx, "quality.csv", quality_csv(envelope))
    with session_scope(ctx.sessions) as s:
        art = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=json_file,
            kind="quality_report",
            media_type=MEDIA["json"],
            run_id=ctx.run_id,
        )
        art_csv = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=csv_file,
            kind="quality_report_csv",
            media_type=MEDIA["csv"],
            run_id=ctx.run_id,
        )
        r = envelope.result
        record = QualityReportRecord(
            id=new_id(),
            dataset_version_id=version_id,
            run_id=ctx.run_id,
            method_id=envelope.method.id,
            method_version=envelope.method.version,
            config=config.model_dump(mode="json"),
            artifact_id=art.id,
            csv_artifact_id=art_csv.id,
            passed=r.passed,
            failed=r.failed,
            not_evaluated=r.not_evaluated,
        )
        s.add(record)
        return {"quality_report_id": record.id, "passed": r.passed, "failed": r.failed}


def _analysis_title(title: str, variables: dict[str, list[str]]) -> str:
    named = [v for vs in variables.values() for v in vs]
    text = f"{title}: {', '.join(named)}" if named else title
    return text if len(text) <= 200 else text[:197] + "..."


def handle_analysis(ctx: JobContext) -> dict[str, Any]:
    """Run a registered statistical method on a verified snapshot (same code as CLI/nodes)."""
    # Imported lazily: the scientific stack is only needed by analysis jobs, and job
    # processes should start (and respond to cancellation) quickly for every other kind.
    from axiom_engine.stats.core import run_method  # noqa: PLC0415
    from axiom_engine.stats.registry import get_method  # noqa: PLC0415

    method = get_method(ctx.payload["method_id"])
    if method.version != int(ctx.payload.get("method_version", method.version)):
        raise EngineError(
            "method_version_unavailable",
            f"Method {method.id} v{ctx.payload.get('method_version')} is not installed.",
        )
    version_id, locator, digest, schema, _, _, _ = _load_version(ctx)
    path = ctx.store.resolve(locator)
    if not ctx.store.verify(locator, digest):
        raise EngineError("artifact_corrupt", "The snapshot failed checksum verification.")
    envelope = run_method(
        method,
        path,
        schema,
        ctx.payload.get("config") or {},
        ctx.exec_ctx,
        dataset_version_id=version_id,
        artifact_digest=digest,
        run_id=ctx.run_id,
    )
    ctx.exec_ctx.check_cancelled()
    out = _write(
        ctx, "analysis.json", json.dumps(envelope.model_dump(mode="json"), ensure_ascii=False)
    )
    with session_scope(ctx.sessions) as s:
        art = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=out,
            kind="statistical_result",
            media_type=MEDIA["json"],
            run_id=ctx.run_id,
        )
        record = AnalysisResult(
            id=new_id(),
            project_id=ctx.project_id,
            dataset_version_id=version_id,
            run_id=ctx.run_id,
            method_id=method.id,
            method_version=method.version,
            config=envelope.parameters,
            status=envelope.status.value,
            title=_analysis_title(method.title, envelope.result.variables),
            n_rows=envelope.result.sample.n_rows,
            n_used=envelope.result.sample.n_used,
            artifact_id=art.id,
        )
        s.add(record)
        return {
            "analysis_result_id": record.id,
            "artifact_id": art.id,
            "status": record.status,
        }


def _metric_summary(env: Any) -> dict[str, Any]:
    r = env.result
    sel = next((c for c in r.candidates if c.selected), None)
    base = next((c for c in r.candidates if c.is_baseline and c.failed_reason is None), None)
    evaluation = {
        "forecast": "rolling-origin backtest",
        "clustering": "internal (no ground truth)",
    }.get(r.task, "held-out test rows")
    return {
        "selected": {m.name: m.value for m in sel.test} if sel else {},
        "selected_cv": {m.name: m.value for m in sel.cv} if sel else {},
        "baseline": {m.name: m.value for m in base.test} if base else None,
        "baseline_model": base.model_id if base else None,
        "evaluation": evaluation,
    }


def handle_model_train(ctx: JobContext) -> dict[str, Any]:
    """Train via the shared engine entry point, then persist the envelope, the signed model
    bundle and the held-out/forecast predictions in one metadata transaction."""
    from axiom_engine.ml.bundle import ModelSigner  # noqa: PLC0415 - scientific stack, lazy
    from axiom_engine.ml.core import ENGINE_VERSION, run_training  # noqa: PLC0415
    from axiom_engine.ml.predict import write_predictions  # noqa: PLC0415

    version_id, locator, digest, schema, _, _, _ = _load_version(ctx)
    path = ctx.store.resolve(locator)
    if not ctx.store.verify(locator, digest):
        raise EngineError("artifact_corrupt", "The snapshot failed checksum verification.")
    envelope, out = run_training(
        path,
        schema,
        ctx.payload["config"],
        ctx.exec_ctx,
        dataset_version_id=version_id,
        artifact_digest=digest,
        run_id=ctx.run_id,
    )
    ctx.exec_ctx.check_cancelled()
    env_file = _write(ctx, "model_result.json", envelope.model_dump_json())
    bundle_file = ctx.exec_ctx.temp_dir / "model.bin"
    tag = ModelSigner.for_workspace(ctx.store.root).dump(out.bundle, bundle_file)
    pred_file = ctx.exec_ctx.temp_dir / "predictions.parquet"
    write_predictions(out.predictions, pred_file, ctx.exec_ctx)
    r = envelope.result
    with session_scope(ctx.sessions) as s:
        env_art = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=env_file,
            kind="model_result",
            media_type=MEDIA["json"],
            run_id=ctx.run_id,
        )
        model_art = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=bundle_file,
            kind="model",
            media_type="application/octet-stream",
            run_id=ctx.run_id,
        )
        pred_art = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=pred_file,
            kind="predictions",
            media_type=PARQUET,
            run_id=ctx.run_id,
        )
        record = ModelVersion(
            id=new_id(),
            project_id=ctx.project_id,
            dataset_version_id=version_id,
            run_id=ctx.run_id,
            name=r.model_card.name[:200],
            task=r.task,
            algorithm=r.selected_model or "",
            engine_version=ENGINE_VERSION,
            status=envelope.status.value,
            target=r.target,
            primary_metric=r.primary_metric,
            metrics=_metric_summary(envelope),
            feature_schema=[f.model_dump(mode="json") for f in r.features],
            config=envelope.parameters,
            envelope_artifact_id=env_art.id,
            model_artifact_id=model_art.id,
            model_tag=tag,
            predictions_artifact_id=pred_art.id,
            environment_hash=envelope.provenance.environment_hash,
        )
        s.add(record)
        return {"model_version_id": record.id, "status": record.status}


def handle_model_predict(ctx: JobContext) -> dict[str, Any]:
    """Score a dataset version with a verified model bundle; the output becomes a new
    version of the model's prediction dataset (immutable, profiled like any import)."""
    from axiom_engine.ml.bundle import ModelSigner  # noqa: PLC0415
    from axiom_engine.ml.predict import (  # noqa: PLC0415
        parquet_schema,
        predict_dataset,
        write_predictions,
    )

    with session_scope(ctx.sessions) as s:
        mv = s.get(ModelVersion, ctx.payload["model_version_id"])
        if mv is None or mv.project_id != ctx.project_id:
            raise EngineError("model_missing", "The model version does not exist.")
        model_art = _artifact(s, mv.model_artifact_id, ctx.project_id)
        model_locator, model_digest, tag = model_art.locator, model_art.digest, mv.model_tag
        mv_id, mv_name = mv.id, mv.name
    if not ctx.store.verify(model_locator, model_digest):
        raise EngineError("artifact_corrupt", "The model file failed checksum verification.")
    bundle = ModelSigner.for_workspace(ctx.store.root).load(ctx.store.resolve(model_locator), tag)
    version_id, locator, digest, schema, _, _, _ = _load_version(ctx)
    path = ctx.store.resolve(locator)
    if not ctx.store.verify(locator, digest):
        raise EngineError("artifact_corrupt", "The snapshot failed checksum verification.")
    keep = list(ctx.payload.get("keep_columns") or [])
    frame, report = predict_dataset(bundle, path, schema, ctx.exec_ctx, keep_columns=keep)
    report.model_version_id = mv_id
    ctx.exec_ctx.check_cancelled()
    out_file = ctx.exec_ctx.temp_dir / "scored.parquet"
    n = write_predictions(frame, out_file, ctx.exec_ctx, source=path, keep_columns=keep)
    out_schema = parquet_schema(out_file, ctx.exec_ctx)
    with session_scope(ctx.sessions) as s:
        art = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=out_file,
            kind="normalized_snapshot",
            media_type=PARQUET,
            run_id=ctx.run_id,
        )
        name = f"Predictions - {mv_name}"[:110] + f" - {mv_id[:6]}"
        dataset = s.scalar(
            select(Dataset).where(
                Dataset.project_id == ctx.project_id, Dataset.name_key == name_key(name)
            )
        )
        if dataset is None:
            dataset = Dataset(
                id=new_id(), project_id=ctx.project_id, name=name, name_key=name_key(name)
            )
            s.add(dataset)
            s.flush()
        max_version = s.scalar(
            select(func.max(DatasetVersion.version_number)).where(
                DatasetVersion.dataset_id == dataset.id
            )
        )
        version = DatasetVersion(
            id=new_id(),
            dataset_id=dataset.id,
            version_number=int(max_version or 0) + 1,
            parent_version_id=dataset.latest_version_id,
            upload_id=None,
            raw_artifact_id=art.id,
            normalized_artifact_id=art.id,
            digest=art.digest,
            schema_json=out_schema.model_dump(mode="json"),
            row_count=n,
            rejected_line_count=0,
            source_format="predictions",
            import_options={
                "model_version_id": mv_id,
                "input_dataset_version_id": version_id,
                "keep_columns": keep,
            },
            warnings=[{"code": "prediction_warning", "message": w} for w in report.warnings],
            import_run_id=ctx.run_id,
        )
        s.add(version)
        s.flush()
        dataset.latest_version_id = version.id
        rec = ModelPrediction(
            id=new_id(),
            project_id=ctx.project_id,
            model_version_id=mv_id,
            input_dataset_version_id=version_id,
            output_dataset_version_id=version.id,
            run_id=ctx.run_id,
            report=report.model_dump(mode="json"),
            n_rows=n,
        )
        s.add(rec)
        jobq.enqueue(
            s,
            project_id=ctx.project_id,
            kind="dataset.profile",
            payload={"dataset_version_id": version.id, "config": ProfileConfig().model_dump()},
            parameters=ProfileConfig().model_dump(),
            input_manifest={"dataset_version_id": version.id, "digest": art.digest},
        )
        return {
            "prediction_id": rec.id,
            "dataset_id": dataset.id,
            "dataset_version_id": version.id,
            "n_rows": n,
        }


def _decision_summary(env: Any) -> dict[str, Any]:
    if env.solve is not None:
        s = env.solve
        return {
            "status": s.status,
            "objective": s.objective_value,
            "recommendation_allowed": s.recommendation_allowed,
            "gap": s.gap,
            "problem_class": s.problem_class,
            "runtime_s": s.runtime_s,
        }
    if env.sweep is not None:
        return {
            "points": len(env.sweep),
            "feasible_points": sum(1 for p in env.sweep if p["status"] in {"optimal", "feasible"}),
        }
    if env.scenarios is not None:
        return {
            "scenarios": [
                {
                    "name": r["name"],
                    "status": r["result"]["status"],
                    "objective": r["result"]["objective_value"],
                }
                for r in env.scenarios
            ]
        }
    mc = env.monte_carlo
    return {
        "mode": mc.mode,
        "samples": mc.samples,
        "seed": mc.seed,
        "mean": mc.objective.mean,
        "p05": mc.objective.p05,
        "p95": mc.objective.p95,
    }


def handle_decision(ctx: JobContext) -> dict[str, Any]:
    """Solve / sweep / compare scenarios / Monte Carlo for one immutable model revision."""
    from axiom_engine.contracts.optimization import (  # noqa: PLC0415 - lazy, job-specific
        DecisionRunConfig,
        OptimizationModel,
    )
    from axiom_engine.optimization.runs import execute, model_sha256  # noqa: PLC0415

    with session_scope(ctx.sessions) as s:
        rev = s.get(DecisionModelRevision, ctx.payload["revision_id"])
        dm = s.get(DecisionModel, rev.model_id) if rev is not None else None
        if rev is None or dm is None or dm.project_id != ctx.project_id:
            raise EngineError(
                "decision_model_missing", "The decision model revision does not exist."
            )
        spec, sha, number, model_id = rev.spec, rev.sha256, rev.number, dm.id
    model = OptimizationModel.model_validate(spec)
    if model_sha256(model) != sha:
        raise EngineError(
            "artifact_corrupt", "The model revision does not match its recorded hash."
        )
    config = DecisionRunConfig.model_validate(ctx.payload["config"])
    env = execute(
        model, config, ctx.exec_ctx, model_id=model_id, revision=number, run_id=ctx.run_id
    )
    ctx.exec_ctx.check_cancelled()
    out = _write(ctx, "decision_run.json", env.model_dump_json())
    with session_scope(ctx.sessions) as s:
        art = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=out,
            kind="decision_run",
            media_type=MEDIA["json"],
            run_id=ctx.run_id,
        )
        rec = DecisionRun(
            id=new_id(),
            project_id=ctx.project_id,
            model_id=model_id,
            revision_id=ctx.payload["revision_id"],
            run_id=ctx.run_id,
            kind=config.kind,
            label=str(ctx.payload.get("label") or config.kind)[:120],
            status=env.status,
            summary=_decision_summary(env),
            artifact_id=art.id,
        )
        s.add(rec)
        return {"decision_run_id": rec.id, "status": rec.status}


def handle_report_render(ctx: JobContext) -> dict[str, Any]:
    """Render a report from stored artifacts (same code as the API's render route)."""
    from axiom_api.persistence.models import Report  # noqa: PLC0415
    from axiom_api.services.report_store import render_and_store  # noqa: PLC0415

    with session_scope(ctx.sessions) as s:
        report = s.get(Report, ctx.payload["report_id"])
        if report is None or report.project_id != ctx.project_id:
            raise EngineError("report_missing", "The report no longer exists.")
        rec = render_and_store(s, ctx.store, report, run_id=ctx.run_id)
        return {"report_render_id": rec.id, "claims": rec.claims, "evidence": rec.evidence}


HANDLERS: dict[str, Handler] = {
    "dataset.import": handle_import,
    "dataset.profile": handle_profile,
    "dataset.quality": handle_quality,
    "analysis.run": handle_analysis,
    "model.train": handle_model_train,
    "model.predict": handle_model_predict,
    "decision.run": handle_decision,
    "report.render": handle_report_render,
}

__all__ = ["HANDLERS", "Handler", "Job", "JobContext"]


def handle_workflow(ctx: JobContext) -> dict[str, Any]:
    """Execute a resolved workflow revision; persist node runs, artifacts and lineage live."""
    graph = WorkflowGraph.model_validate(ctx.payload["resolved_graph"])
    use_cache = bool(ctx.payload.get("use_cache", True))
    registry = builtin_registry()
    with session_scope(ctx.sessions) as s:
        plan, report = plan_graph(graph, registry, schema_lookup(s, ctx.project_id))
        if plan is None:
            raise EngineError(
                "invalid_workflow",
                "The workflow is not valid.",
                {"errors": [e.model_dump() for e in report.errors]},
            )
        node_run_ids: dict[str, str] = {}
        for pos, node_id in enumerate(plan.order):
            spec = plan.nodes[node_id]
            row = NodeRun(
                id=new_id(),
                run_id=ctx.run_id,
                node_id=node_id,
                node_type=spec.type,
                node_version=spec.version,
                status="pending",
                position=pos,
                resolved_config=plan.configs[node_id].model_dump(mode="json"),
            )
            s.add(row)
            node_run_ids[node_id] = row.id
    produced: dict[tuple[str, str], str] = {}  # (node, port) -> artifact id

    def on_start(node_id: str) -> None:
        with session_scope(ctx.sessions) as s:
            nr = s.get(NodeRun, node_run_ids[node_id])
            if nr is not None:
                nr.status = "running"

    def on_finish(rec: NodeRunRecord) -> None:
        with session_scope(ctx.sessions) as s:
            nr = s.get(NodeRun, node_run_ids[rec.node_id])
            if nr is None:
                return
            outs = []
            for ref in rec.outputs:
                art = artifact_for_ref(s, ctx.project_id, ref, ctx.run_id)
                produced[(rec.node_id, ref.port)] = art.id
                outs.append({**ref.model_dump(mode="json"), "artifact_id": art.id})
                for port, edge in plan.incoming[rec.node_id].items():
                    src_art = produced.get((edge.from_node, edge.from_port))
                    if src_art and src_art != art.id:
                        s.add(
                            LineageEdge(
                                id=new_id(),
                                run_id=ctx.run_id,
                                node_run_id=nr.id,
                                input_artifact_id=src_art,
                                output_artifact_id=art.id,
                                relation=f"{rec.node_type}:{port}->{ref.port}",
                            )
                        )
            nr.status = rec.status.value
            nr.cache_key = rec.cache_key
            nr.cache_hit = rec.cache_hit
            nr.inputs = rec.inputs
            nr.outputs = outs
            nr.rows_in = rec.rows_in
            nr.rows_out = rec.rows_out
            nr.diagnostics = rec.diagnostics
            nr.warnings = [w.model_dump(mode="json") for w in rec.warnings]
            nr.duration_ms = rec.duration_ms
            nr.error_code = rec.error_code
            nr.error_message = rec.error_message
            nr.error_details = rec.error_details
            nr.finished_at = utcnow()

    summary = execute_graph(
        graph,
        registry,
        DbResolver(ctx.sessions, ctx.project_id),
        ctx.store,
        ctx.exec_ctx,
        cache=DbNodeCache(ctx.sessions, ctx.project_id, ctx.run_id) if use_cache else None,
        hooks=ExecutionHooks(on_node_start=on_start, on_node_finish=on_finish),
        run_id=ctx.run_id,
    )
    counts: dict[str, int] = {}
    for n in summary.nodes:
        counts[n.status.value] = counts.get(n.status.value, 0) + 1
    if summary.status is NodeRunStatus.CANCELLED:
        raise OperationCancelledError
    if summary.status is NodeRunStatus.FAILED:
        failed = [n.node_id for n in summary.nodes if n.status is NodeRunStatus.FAILED]
        raise EngineError(
            "workflow_failed",
            f"{len(failed)} node(s) failed: {', '.join(failed)}.",
            {"failed_nodes": failed, "node_status_counts": counts},
        )
    return {
        "graph_digest": summary.graph_digest,
        "node_status_counts": counts,
        "cache_hits": sum(n.cache_hit for n in summary.nodes),
    }


HANDLERS["workflow.run"] = handle_workflow


def handle_connector_check(ctx: JobContext) -> dict[str, Any]:
    from axiom_runner.connector_handlers import handle_check  # noqa: PLC0415

    return handle_check(ctx)


def handle_connector_load(ctx: JobContext) -> dict[str, Any]:
    from axiom_runner.connector_handlers import handle_load  # noqa: PLC0415

    return handle_load(ctx)


HANDLERS["connector.check"] = handle_connector_check
HANDLERS["connector.load"] = handle_connector_load

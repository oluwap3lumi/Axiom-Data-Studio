"""``axiom`` CLI: validate, run and export workflows against explicit local inputs.

Accepts a portable manifest (``axiom.workflow-manifest``), a workflow document
(``{"graph": ..., "layout": ...}``) or a bare graph. Inputs are given explicitly as
``--input <dataset_version_id>=<path.parquet>``; with a manifest, each input's sha256 must
match the pinned digest unless ``--allow-digest-mismatch`` is passed. Uses the engine only:
no web UI or API is needed.

``axiom methods`` lists the statistical method registry; ``axiom analyze`` runs one method
on a Parquet snapshot with the same engine code as the API runner and workflow nodes.

Exit codes: 0 success, 1 run failed, 2 invalid workflow/arguments, 3 cancelled.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import duckdb

from axiom_engine.compiler.manifest import PortableManifest
from axiom_engine.compiler.sql import emit_sql, placeholder
from axiom_engine.contracts.schema import (
    ColumnSchema,
    DatasetSchema,
    logical_from_duckdb,
    quote_literal,
)
from axiom_engine.contracts.workflow import (
    NodeRunStatus,
    OutputRef,
    PortType,
    WorkflowDocument,
    WorkflowGraph,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.execution.executor import FileNodeCache, execute_graph
from axiom_engine.execution.planner import validate_graph
from axiom_engine.nodes import builtin_registry
from axiom_engine.storage.local import LocalArtifactStore, sha256_file

EXT = {"application/vnd.apache.parquet": "parquet", "application/json": "json", "text/csv": "csv"}


class CliError(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def load_workflow(path: Path) -> tuple[WorkflowGraph, PortableManifest | None]:
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(f"cannot read workflow file: {exc}") from exc
    if isinstance(data, dict) and data.get("kind") == "axiom.workflow-manifest":
        manifest = PortableManifest.model_validate(data)
        return manifest.resolved_graph, manifest
    if isinstance(data, dict) and "graph" in data:
        return WorkflowDocument.model_validate(data).graph, None
    return WorkflowGraph.model_validate(data), None


def parse_inputs(values: list[str]) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for item in values:
        if "=" not in item:
            raise CliError(f"--input must be <dataset_version_id>=<path>, got {item!r}")
        key, raw = item.split("=", 1)
        path = Path(raw)
        if not path.is_file():
            raise CliError(f"input file not found: {raw}")
        out[key.strip()] = path
    return out


def infer_schema(path: Path) -> DatasetSchema:
    con = duckdb.connect()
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


class CliResolver:
    """Copies explicit input files into the workspace store and serves them by version id."""

    def __init__(
        self,
        store: LocalArtifactStore,
        inputs: dict[str, Path],
        manifest: PortableManifest | None,
        allow_mismatch: bool,
    ) -> None:
        self.refs: dict[str, OutputRef] = {}
        expected = {i.dataset_version_id: i for i in (manifest.inputs if manifest else [])}
        for version_id, path in inputs.items():
            digest = "sha256:" + sha256_file(path)[0]
            pinned = expected.get(version_id)
            if pinned and pinned.digest != digest and not allow_mismatch:
                raise CliError(
                    f"input {version_id} has digest {digest[:19]}… but the manifest pins "
                    f"{pinned.digest[:19]}… (use --allow-digest-mismatch to override)"
                )
            staged = store.new_staging_dir() / "input.parquet"
            shutil.copyfile(path, staged)
            blob = store.commit_file(staged)
            schema = pinned.dataset_schema if pinned else infer_schema(path)
            count = (
                duckdb.connect()
                .execute(f"SELECT count(*) FROM read_parquet({quote_literal(str(path))})")
                .fetchone()
            )
            self.refs[version_id] = OutputRef(
                port="table",
                port_type=PortType.TABLE,
                digest=blob.digest,
                locator=blob.locator,
                media_type="application/vnd.apache.parquet",
                byte_size=blob.byte_size,
                row_count=int(count[0]) if count else 0,
                dataset_schema=schema,
            )
        missing = [v for v in expected if v not in self.refs]
        if missing:
            raise CliError(f"missing --input for dataset version(s): {', '.join(missing)}")

    def dataset_version(self, version_id: str) -> OutputRef:
        if version_id not in self.refs:
            raise EngineError("dataset_version_not_found", f"no --input given for {version_id}")
        return self.refs[version_id]

    def schema_of(self, version_id: str) -> DatasetSchema | None:
        ref = self.refs.get(version_id)
        return ref.dataset_schema if ref else None


def cmd_validate(args: argparse.Namespace) -> int:
    graph, manifest = load_workflow(Path(args.workflow))
    store = LocalArtifactStore(Path(args.workspace))
    resolver = CliResolver(store, parse_inputs(args.input), manifest, args.allow_digest_mismatch)
    report = validate_graph(graph, builtin_registry(), resolver.schema_of)
    print(json.dumps(report.model_dump(mode="json", exclude={"schemas"}), indent=2))
    return 0 if report.valid else 2


def cmd_run(args: argparse.Namespace) -> int:
    graph, manifest = load_workflow(Path(args.workflow))
    workspace = Path(args.workspace)
    store = LocalArtifactStore(workspace)
    resolver = CliResolver(store, parse_inputs(args.input), manifest, args.allow_digest_mismatch)
    cache = None if args.no_cache else FileNodeCache(workspace / "cache")
    summary = execute_graph(
        graph, builtin_registry(), resolver, store, ExecutionContext(workspace / "tmp"), cache=cache
    )
    for n in summary.nodes:
        extra = "cached" if n.cache_hit else (n.error_code or "")
        rows = "" if n.rows_out is None else f"{n.rows_out} rows"
        print(f"{n.status.value:<10} {n.node_id:<24} {n.node_type:<22} {rows:<14} {extra}")
    out = Path(args.out) if args.out else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
        (out / "run.json").write_text(
            json.dumps(summary.model_dump(mode="json"), indent=2), encoding="utf-8"
        )
        for n in summary.nodes:
            for o in n.outputs:
                if n.node_type == "dataset.source":
                    continue
                target = out / f"{n.node_id}.{o.port}.{EXT.get(o.media_type, 'bin')}"
                shutil.copyfile(store.resolve(o.locator), target)
    if summary.status is NodeRunStatus.CANCELLED:
        return 3
    return 0 if summary.status is NodeRunStatus.SUCCEEDED else 1


def cmd_export_sql(args: argparse.Namespace) -> int:
    graph, manifest = load_workflow(Path(args.workflow))
    if manifest is None:
        raise CliError("export-sql needs a portable manifest (schemas of pinned inputs)")
    schemas = {i.dataset_version_id: i.dataset_schema for i in manifest.inputs}
    export = emit_sql(graph, builtin_registry(), schemas.get, args.target)
    if not export.supported or export.sql is None:
        print("SQL export is not supported for this selection:", file=sys.stderr)
        for b in export.blockers:
            print(f"  - {b}", file=sys.stderr)
        return 2
    sql = export.sql
    for version_id, path in parse_inputs(args.input).items():
        sql = sql.replace(placeholder(version_id), quote_literal(str(path.resolve())))
    for note in export.limitations:
        print(f"-- note: {note}", file=sys.stderr)
    print(sql)
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """Write the export bundle (script, notebook, SQL, capability map) for a manifest."""
    from axiom_engine.compiler.bundle import build_bundle  # noqa: PLC0415

    graph, manifest = load_workflow(Path(args.workflow))
    del graph
    if manifest is None:
        raise CliError("export needs a portable manifest (GET /workflow-revisions/<id>/manifest)")
    data = parse_inputs(args.include_input) if args.include_input else None
    bundle = build_bundle(manifest, data_files=data)
    out = Path(args.out)
    if out.suffix == ".zip":
        out.write_bytes(bundle.zip_bytes())
    else:
        out.mkdir(parents=True, exist_ok=True)
        bundle.write_dir(out)
    sql = sum(1 for c in bundle.capabilities if c["sql"]["supported"])
    print(f"exported {len(bundle.files)} files to {out} ({sql} SQL queries)")
    return 0


def _json_arg(value: str) -> Any:
    """Inline JSON, or ``@path`` to read JSON from a file."""
    try:
        text = Path(value[1:]).read_text(encoding="utf-8") if value.startswith("@") else value
        return json.loads(text)
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(f"invalid JSON argument: {exc}") from exc


def cmd_methods(args: argparse.Namespace) -> int:
    from axiom_engine.stats.registry import list_methods  # noqa: PLC0415 - optional extra

    methods = list_methods()
    if args.json:
        print(json.dumps([m.model_dump(mode="json") for m in methods], indent=2))
    else:
        for m in methods:
            print(f"{m.id:<22} v{m.version}  {m.family:<12} {m.title}")
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    from axiom_engine.stats.core import run_method  # noqa: PLC0415 - optional extra
    from axiom_engine.stats.registry import get_method  # noqa: PLC0415

    data = Path(args.data)
    if not data.is_file():
        raise CliError(f"input file not found: {args.data}")
    schema = (
        DatasetSchema.model_validate(_json_arg(args.schema)) if args.schema else infer_schema(data)
    )
    config = _json_arg(args.config)
    if not isinstance(config, dict):
        raise CliError("--config must be a JSON object")
    workspace = Path(args.workspace)
    env = run_method(
        get_method(args.method),
        data,
        schema,
        config,
        ExecutionContext(workspace / "tmp"),
        dataset_version_id=args.dataset_version_id,
        artifact_digest=f"sha256:{sha256_file(data)[0]}",
    )
    text = json.dumps(env.model_dump(mode="json"), indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(
            f"{env.status.value}: {env.method.id} n_used={env.result.sample.n_used} -> {args.out}"
        )
    else:
        print(text)
    return 0


def cmd_train(args: argparse.Namespace) -> int:
    """Train with the same engine entry point as the API runner. Writes the result envelope
    and (optionally) the held-out/forecast predictions. Model bundles are not written by the
    CLI: they are only persisted, signed and reloaded inside a workspace (API/runner)."""
    from axiom_engine.ml.core import run_training  # noqa: PLC0415 - optional extra
    from axiom_engine.ml.predict import write_predictions  # noqa: PLC0415

    data = Path(args.data)
    if not data.is_file():
        raise CliError(f"input file not found: {args.data}")
    schema = (
        DatasetSchema.model_validate(_json_arg(args.schema)) if args.schema else infer_schema(data)
    )
    config = _json_arg(args.config)
    if not isinstance(config, dict):
        raise CliError("--config must be a JSON object")
    ctx = ExecutionContext(Path(args.workspace) / "tmp")
    env, out = run_training(
        data,
        schema,
        config,
        ctx,
        dataset_version_id=args.dataset_version_id,
        artifact_digest=f"sha256:{sha256_file(data)[0]}",
    )
    text = json.dumps(env.model_dump(mode="json"), indent=2, ensure_ascii=False)
    if args.predictions:
        write_predictions(out.predictions, Path(args.predictions), ctx)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        r = env.result
        print(f"{env.status.value}: {env.method.id} selected={r.selected_model} -> {args.out}")
    else:
        print(text)
    return 0


def cmd_optimize(args: argparse.Namespace) -> int:
    """Solve / sweep / scenarios / Monte Carlo for a model file (same engine as the runner)."""
    from axiom_engine.contracts.optimization import (  # noqa: PLC0415
        DecisionRunConfig,
        OptimizationModel,
    )
    from axiom_engine.optimization.runs import execute  # noqa: PLC0415
    from axiom_engine.optimization.templates import build  # noqa: PLC0415

    raw = _json_arg(args.model)
    if not isinstance(raw, dict):
        raise CliError("--model must be a JSON object")
    try:
        model = build(raw) if "template" in raw else OptimizationModel.model_validate(raw)
        config = DecisionRunConfig.model_validate(_json_arg(args.config))
    except ValueError as exc:
        raise CliError(f"invalid model or config: {exc}") from exc
    env = execute(model, config, ExecutionContext(Path(args.workspace) / "tmp"))
    text = env.model_dump_json(indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"{env.status}: {env.kind} ({env.model.sha256[:19]}) -> {args.out}")
    else:
        print(text)
    return 0


def cmd_power(args: argparse.Namespace) -> int:
    from axiom_engine.stats.power import PowerRequest, power_analysis  # noqa: PLC0415

    try:
        req = PowerRequest.model_validate(_json_arg(args.config))
    except ValueError as exc:
        raise CliError(f"invalid power request: {exc}") from exc
    print(json.dumps(power_analysis(req).model_dump(mode="json"), indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="axiom", description="Axiom Data Studio command line")
    sub = p.add_subparsers(dest="command", required=True)
    for name, fn in (("validate", cmd_validate), ("run", cmd_run)):
        s = sub.add_parser(name)
        s.add_argument("workflow")
        s.add_argument("--input", action="append", default=[], metavar="VERSION_ID=PATH")
        s.add_argument("--workspace", default=".axiom-cli")
        s.add_argument("--allow-digest-mismatch", action="store_true")
        if name == "run":
            s.add_argument("--no-cache", action="store_true")
            s.add_argument("--out")
        s.set_defaults(func=fn)
    s = sub.add_parser("export-sql")
    s.add_argument("workflow")
    s.add_argument("--target", required=True)
    s.add_argument("--input", action="append", default=[], metavar="VERSION_ID=PATH")
    s.set_defaults(func=cmd_export_sql)
    s = sub.add_parser("export", help="write a runnable export bundle for a manifest")
    s.add_argument("workflow", help="portable manifest JSON")
    s.add_argument("--out", required=True, help="directory, or a path ending in .zip")
    s.add_argument(
        "--include-input",
        action="append",
        default=[],
        metavar="VERSION_ID=PATH",
        help="opt in to copying an input snapshot into data/",
    )
    s.set_defaults(func=cmd_export)
    s = sub.add_parser("methods", help="list registered statistical methods")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_methods)
    s = sub.add_parser("analyze", help="run a statistical method on a Parquet file")
    s.add_argument("data", help="Parquet snapshot")
    s.add_argument("--method", required=True)
    s.add_argument("--config", default="{}", help="JSON object or @file.json")
    s.add_argument(
        "--schema", help="DatasetSchema JSON or @file (keeps declared units); default: inferred"
    )
    s.add_argument("--dataset-version-id")
    s.add_argument("--out", help="write the result envelope here instead of stdout")
    s.add_argument("--workspace", default=".axiom-cli")
    s.set_defaults(func=cmd_analyze)
    s = sub.add_parser("train", help="train/evaluate a predictive model on a Parquet file")
    s.add_argument("data", help="Parquet snapshot")
    s.add_argument("--config", required=True, help="TrainingConfig JSON or @file.json")
    s.add_argument("--schema", help="DatasetSchema JSON or @file; default: inferred")
    s.add_argument("--dataset-version-id")
    s.add_argument("--out", help="write the result envelope here instead of stdout")
    s.add_argument("--predictions", help="write held-out/forecast predictions (Parquet)")
    s.add_argument("--workspace", default=".axiom-cli")
    s.set_defaults(func=cmd_train)
    s = sub.add_parser("optimize", help="solve an optimisation model (or template) from JSON")
    s.add_argument(
        "--model", required=True, help="OptimizationModel or template JSON, or @file.json"
    )
    s.add_argument("--config", default='{"kind": "solve"}', help="DecisionRunConfig JSON or @file")
    s.add_argument("--out", help="write the run envelope here instead of stdout")
    s.add_argument("--workspace", default=".axiom-cli")
    s.set_defaults(func=cmd_optimize)
    s = sub.add_parser("power", help="power / sample-size analysis (no data)")
    s.add_argument("--config", required=True, help="PowerRequest JSON or @file.json")
    s.set_defaults(func=cmd_power)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        code = int(args.func(args))
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        code = exc.code
    except EngineError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        code = 2
    if argv is None:
        sys.exit(code)
    return code

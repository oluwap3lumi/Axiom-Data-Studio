"""Engine-level helpers for workflow tests: snapshot CSV fixtures and resolve them by id."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import duckdb

from axiom_engine.contracts.ingestion import ColumnSpec, CsvDialect, ImportOptions
from axiom_engine.contracts.schema import LogicalType
from axiom_engine.contracts.workflow import EdgeSpec, NodeSpec, OutputRef, PortType, WorkflowGraph
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.csv import import_csv
from axiom_engine.storage.local import LocalArtifactStore

ORDERS_TYPES = [
    ("order_id", LogicalType.INTEGER, None, None),
    ("customer_id", LogicalType.STRING, None, None),
    ("order_date", LogicalType.DATE, None, None),
    ("amount", LogicalType.DECIMAL, 12, 2),
    ("quantity", LogicalType.INTEGER, None, None),
    ("status", LogicalType.STRING, None, None),
]
CUSTOMER_TYPES = [
    ("customer_id", LogicalType.STRING, None, None),
    ("name", LogicalType.STRING, None, None),
    ("segment", LogicalType.STRING, None, None),
    ("country", LogicalType.STRING, None, None),
]


class MemResolver:
    def __init__(self) -> None:
        self.refs: dict[str, OutputRef] = {}

    def dataset_version(self, version_id: str) -> OutputRef:
        if version_id not in self.refs:
            raise EngineError("dataset_version_not_found", "unknown version")
        return self.refs[version_id]


def snapshot(
    store: LocalArtifactStore,
    resolver: MemResolver,
    csv_path: Path,
    types: list[tuple[str, LogicalType, int | None, int | None]],
    tmp: Path,
    *,
    units: dict[str, str] | None = None,
) -> str:
    ctx = ExecutionContext(tmp / f"ctx-{uuid.uuid4().hex[:6]}")
    cols = [
        ColumnSpec(
            source_index=i,
            name=n,
            logical_type=t,
            precision=p,
            scale=s,
            unit=(units or {}).get(n),
        )
        for i, (n, t, p, s) in enumerate(types)
    ]
    dialect = CsvDialect(delimiter=",", quote='"', escape='"', has_header=True, skip_rows=0)
    outcome, pq, _ = import_csv(
        csv_path, ImportOptions(dialect=dialect, columns=cols), tmp / uuid.uuid4().hex, ctx
    )
    blob = store.commit_file(pq)
    version_id = str(uuid.uuid4())
    resolver.refs[version_id] = OutputRef(
        port="table",
        port_type=PortType.TABLE,
        digest=blob.digest,
        locator=blob.locator,
        media_type="application/vnd.apache.parquet",
        byte_size=blob.byte_size,
        row_count=outcome.row_count,
        dataset_schema=outcome.dataset_schema,
    )
    return version_id


def graph(
    nodes: list[tuple[str, str, dict[str, Any]]], edges: list[tuple[str, str, str, str]]
) -> WorkflowGraph:
    return WorkflowGraph(
        nodes=[NodeSpec(id=i, type=t, version=1, config=c) for i, t, c in nodes],
        edges=[
            EdgeSpec(from_node=a, from_port=ap, to_node=b, to_port=bp) for a, ap, b, bp in edges
        ],
    )


def read_rows(store: LocalArtifactStore, ref: OutputRef) -> list[tuple[Any, ...]]:
    path = store.resolve(ref.locator).as_posix()
    return duckdb.connect().execute(f"SELECT * FROM read_parquet('{path}')").fetchall()

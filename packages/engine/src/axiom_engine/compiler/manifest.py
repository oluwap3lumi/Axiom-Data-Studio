"""Portable workflow manifest (P2.5).

A manifest pins everything needed to replay a revision elsewhere: the resolved graph (every
source points at an exact dataset version), its digest, the expected digest and schema of
each input snapshot, and the engine environment that produced it. It contains no data,
paths or credentials.
"""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.workflow import WorkflowGraph

MANIFEST_SCHEMA_VERSION = 1


class ManifestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    dataset_version_id: str
    digest: str = Field(description="sha256 of the normalized Parquet snapshot")
    row_count: int
    dataset_schema: DatasetSchema


class PortableManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["axiom.workflow-manifest"] = "axiom.workflow-manifest"
    schema_version: int = MANIFEST_SCHEMA_VERSION
    workflow_name: str
    revision_id: str
    version_number: int
    graph_digest: str = Field(description="Digest of the revision graph as saved")
    resolved_graph: WorkflowGraph = Field(description="Graph with every source pinned")
    inputs: list[ManifestInput]
    environment: dict[str, str]
    environment_hash: str
    exported_at: dt.datetime

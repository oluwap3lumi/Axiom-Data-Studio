"""P5C: qualitative documents, codebooks (revisions), annotations and memos.

Revision ID: 0008_qualitative
Revises: 0007_models
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_qualitative"
down_revision = "0007_models"
branch_labels = None
depends_on = None


def _id() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column("id", sa.String(36), primary_key=True)


def _fk(name: str, target: str, *, nullable: bool = False) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(name, sa.String(36), sa.ForeignKey(target), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "qual_documents",
        _id(),
        _fk("project_id", "projects.id"),
        sa.Column("doc_key", sa.String(200), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("external_id", sa.String(200)),
        sa.Column("version_number", sa.Integer, nullable=False),
        _fk("parent_id", "qual_documents.id", nullable=True),
        sa.Column("attributes", sa.JSON, nullable=False),
        _fk("artifact_id", "artifacts.id"),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("char_length", sa.Integer, nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        _fk("source_dataset_version_id", "dataset_versions.id", nullable=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("project_id", "doc_key", "version_number"),
    )
    op.create_index("ix_qual_documents_project", "qual_documents", ["project_id"])
    op.create_table(
        "qual_codebooks",
        _id(),
        _fk("project_id", "projects.id"),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.Column("current_revision", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("project_id", "name_key"),
    )
    op.create_index("ix_qual_codebooks_project", "qual_codebooks", ["project_id"])
    op.create_table(
        "qual_codebook_revisions",
        _id(),
        _fk("codebook_id", "qual_codebooks.id"),
        sa.Column("number", sa.Integer, nullable=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("notes", sa.JSON, nullable=False),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("codebook_id", "number"),
    )
    op.create_index(
        "ix_qual_codebook_revisions_codebook", "qual_codebook_revisions", ["codebook_id"]
    )
    op.create_table(
        "qual_annotations",
        _id(),
        _fk("project_id", "projects.id"),
        _fk("document_id", "qual_documents.id"),
        _fk("codebook_id", "qual_codebooks.id"),
        sa.Column("code_id", sa.String(32), nullable=False),
        sa.Column("codebook_revision", sa.Integer, nullable=False),
        sa.Column("start", sa.Integer, nullable=False),
        sa.Column("end", sa.Integer, nullable=False),
        sa.Column("quote", sa.Text, nullable=False),
        sa.Column("quote_sha256", sa.String(64), nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("rule", sa.String(200)),
        sa.Column("memo", sa.Text, nullable=False),
        sa.Column("coder", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("reviewed_at", sa.DateTime),
    )
    op.create_index("ix_qual_annotations_document", "qual_annotations", ["document_id"])
    op.create_index("ix_qual_annotations_codebook", "qual_annotations", ["codebook_id"])
    op.create_table(
        "qual_memos",
        _id(),
        _fk("project_id", "projects.id"),
        sa.Column("text", sa.Text, nullable=False),
        _fk("document_id", "qual_documents.id", nullable=True),
        _fk("codebook_id", "qual_codebooks.id", nullable=True),
        sa.Column("code_id", sa.String(32)),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_qual_memos_project", "qual_memos", ["project_id"])


def downgrade() -> None:
    for name in (
        "qual_memos",
        "qual_annotations",
        "qual_codebook_revisions",
        "qual_codebooks",
        "qual_documents",
    ):
        op.drop_table(name)

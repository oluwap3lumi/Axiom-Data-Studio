"""Qualitative workspace (P5C): documents, codebooks with revisions, annotations, memos,
analysis, exports and mixed-methods joins.

Documents are immutable: re-importing a document key creates a new version; annotations stay
attached to the exact version (and text) they were made on. Every annotation stores its quote
and quote hash, checked against the stored text on creation and again on export. Machine
suggestions require explicit consent per request, are stored as ``suggested`` and only count
once a person approves them. Nothing is sent outside this machine.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.db import new_id, session_scope, utcnow
from axiom_api.persistence.models import (
    Dataset,
    DatasetVersion,
    QualAnnotation,
    QualCodebook,
    QualCodebookRevision,
    QualDocument,
    QualMemo,
    Run,
)
from axiom_api.routes.deps import UUID_PATTERN, PageParams
from axiom_api.schemas import Page
from axiom_api.services.catalog import (
    add_artifact,
    add_blob_artifact,
    get_artifact,
    get_project,
    get_version,
    name_key,
)
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.contracts.profile import ProfileConfig
from axiom_engine.contracts.schema import DatasetSchema, quote_ident, quote_literal
from axiom_engine.environment import environment_fingerprint, environment_hash
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ml.predict import parquet_schema
from axiom_engine.qualitative.core import (
    CodebookSnapshot,
    annotations_csv,
    check_span,
    code_path,
    codebook_csv,
    cooccurrence,
    crosstab_by_attribute,
    sha256_text,
    suggest,
    validate_codebook,
    validate_text,
)
from axiom_engine.qualitative.mixed import JoinReport, counts_by_key, mixed_join
from axiom_engine.storage.local import StoredBlob

router = APIRouter(tags=["qualitative"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]
MAX_DATASET_DOCS = 5_000
MAX_ATTRIBUTES = 30


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- schemas ----------------------------------------------------------------------------
class DocumentIn(_Strict):
    name: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1)
    external_id: str | None = Field(
        None, max_length=200, description="Respondent / source id (also the version key)"
    )
    attributes: dict[str, str | int | float | bool | None] = Field(
        default_factory=dict, max_length=MAX_ATTRIBUTES
    )


class DocumentsFromDataset(_Strict):
    dataset_version_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    text_column: str = Field(min_length=1, max_length=128)
    id_column: str = Field(min_length=1, max_length=128)
    attribute_columns: list[str] = Field(default_factory=list, max_length=MAX_ATTRIBUTES)


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    doc_key: str
    name: str
    external_id: str | None
    version_number: int
    parent_id: str | None
    attributes: dict[str, Any]
    sha256: str
    char_length: int
    source: str
    created_at: dt.datetime


class DocumentDetail(DocumentOut):
    text: str
    is_latest: bool


class ImportReport(_Strict):
    created: int
    new_versions: int
    unchanged: int
    skipped_empty: int
    documents: list[DocumentOut]


class CodebookIn(_Strict):
    name: str = Field(min_length=1, max_length=120)
    snapshot: CodebookSnapshot = Field(default_factory=CodebookSnapshot)
    note: str = Field("", max_length=1000)


class CodebookRevise(_Strict):
    base_revision: int = Field(ge=1, description="The revision you edited (optimistic concurrency)")
    snapshot: CodebookSnapshot
    note: str = Field("", max_length=1000)


class CodebookRevisionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    number: int
    snapshot: dict[str, Any]
    notes: list[str]
    note: str
    created_at: dt.datetime


class CodebookOut(BaseModel):
    id: str
    project_id: str
    name: str
    current_revision: int
    snapshot: CodebookSnapshot
    revisions: list[CodebookRevisionOut]


class AnnotationIn(_Strict):
    codebook_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    code_id: str = Field(min_length=6, max_length=32)
    start: int = Field(ge=0)
    end: int = Field(ge=1)
    quote: str = Field(min_length=1, description="Must equal text[start:end] (code points)")
    memo: str = Field("", max_length=4000)
    coder: str = Field("analyst", min_length=1, max_length=80)


class AnnotationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    document_id: str
    codebook_id: str
    code_id: str
    codebook_revision: int
    start: int
    end: int
    quote: str
    quote_sha256: str
    origin: str
    status: str
    rule: str | None
    memo: str
    coder: str
    created_at: dt.datetime
    reviewed_at: dt.datetime | None


class Review(_Strict):
    status: Literal["approved", "rejected", "retracted"]
    coder: str = Field("analyst", min_length=1, max_length=80)


class SuggestIn(_Strict):
    codebook_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    consent: bool = Field(
        description="Explicit opt-in for machine suggestions (keyword rules, local only)"
    )


class MemoIn(_Strict):
    text: str = Field(min_length=1, max_length=20_000)
    document_id: str | None = Field(None, pattern=r"^[0-9a-f-]{36}$")
    codebook_id: str | None = Field(None, pattern=r"^[0-9a-f-]{36}$")
    code_id: str | None = Field(None, max_length=32)


class MemoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    text: str
    document_id: str | None
    codebook_id: str | None
    code_id: str | None
    created_at: dt.datetime


class AnalysisOut(BaseModel):
    codes: list[dict[str, str]]
    unit: str
    matrix: list[list[int]]
    attribute: str | None
    levels: list[str]
    crosstab: list[list[Any]]
    documents: int
    approved_annotations: int
    excluded: dict[str, int]


class MixedIn(_Strict):
    dataset_version_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    key_column: str = Field(min_length=1, max_length=128)


class MixedOut(BaseModel):
    report: JoinReport
    dataset_id: str
    dataset_version_id: str


# --- helpers ----------------------------------------------------------------------------
def _doc_text(session: Session, state: AppState, doc: QualDocument) -> str:
    art = get_artifact(session, doc.artifact_id)
    if not state.store.verify(art.locator, art.digest):
        raise EngineError("artifact_corrupt", "The document text failed checksum verification.")
    # Decode bytes: text-mode reads would turn \r\n into \n and shift every offset.
    text = state.store.resolve(art.locator).read_bytes().decode("utf-8")
    if sha256_text(text) != doc.sha256:
        raise EngineError("artifact_corrupt", "The document text does not match its recorded hash.")
    return text


def _stage_text(state: AppState, text: str) -> StoredBlob:
    """Place document text in the blob store. No metadata is written, so no lock is held;
    a blob that ends up unreferenced is reported (never deleted) by runner maintenance."""
    staging = state.store.new_staging_dir()
    try:
        f = staging / "document.txt"
        f.write_bytes(text.encode("utf-8"))
        return state.store.commit_file(f)
    finally:
        state.store.remove_staging_dir(staging)


def _document_key(name: str, external_id: str | None) -> str:
    key = (external_id or name).strip()
    if not key or len(key) > 200:
        raise EngineError("invalid_document_id", "A document id must have 1 to 200 characters.")
    return key


def _latest_documents(
    session: Session, project_id: str, keys: list[str]
) -> dict[str, QualDocument]:
    """The newest version of each document key, looked up in batches."""
    latest: dict[str, QualDocument] = {}
    unique = sorted(set(keys))
    for i in range(0, len(unique), 500):
        for doc in session.scalars(
            select(QualDocument).where(
                QualDocument.project_id == project_id,
                QualDocument.doc_key.in_(unique[i : i + 500]),
            )
        ):
            have = latest.get(doc.doc_key)
            if have is None or doc.version_number > have.version_number:
                latest[doc.doc_key] = doc
    return latest


def _unchanged(latest: QualDocument | None, digest: str, attributes: dict[str, Any]) -> bool:
    return latest is not None and latest.sha256 == digest and latest.attributes == attributes


def _record_document(
    session: Session,
    project_id: str,
    *,
    key: str,
    name: str,
    text: str,
    digest: str,
    blob: StoredBlob,
    latest: QualDocument | None,
    external_id: str | None,
    attributes: dict[str, Any],
    source: str,
    source_version: str | None,
) -> QualDocument:
    art = add_blob_artifact(
        session,
        project_id=project_id,
        blob=blob,
        kind="document_text",
        media_type="text/plain",
        run_id=None,
    )
    doc = QualDocument(
        id=new_id(),
        project_id=project_id,
        doc_key=key,
        name=name,
        external_id=external_id,
        version_number=(latest.version_number + 1) if latest else 1,
        parent_id=latest.id if latest else None,
        attributes=attributes,
        artifact_id=art.id,
        sha256=digest,
        char_length=len(text),
        source=source,
        source_dataset_version_id=source_version,
    )
    session.add(doc)
    return doc


def _store_document(
    session: Session,
    state: AppState,
    project_id: str,
    *,
    name: str,
    text: str,
    external_id: str | None,
    attributes: dict[str, Any],
    source: str,
    source_version: str | None,
) -> tuple[QualDocument, str]:
    """Create a document or a new version of an existing key. Returns (doc, outcome)."""
    validate_text(text)
    key = _document_key(name, external_id)
    digest = sha256_text(text)
    latest = _latest_documents(session, project_id, [key]).get(key)
    if _unchanged(latest, digest, attributes):
        if latest is None:
            raise RuntimeError("invariant violated: latest is not None")
        return latest, "unchanged"
    doc = _record_document(
        session,
        project_id,
        key=key,
        name=name,
        text=text,
        digest=digest,
        blob=_stage_text(state, text),
        latest=latest,
        external_id=external_id,
        attributes=attributes,
        source=source,
        source_version=source_version,
    )
    session.flush()
    return doc, ("new_version" if latest else "created")


def _codebook(session: Session, codebook_id: str) -> tuple[QualCodebook, QualCodebookRevision]:
    cb = session.get(QualCodebook, codebook_id)
    if cb is None:
        raise not_found("codebook")
    rev = session.scalars(
        select(QualCodebookRevision).where(
            QualCodebookRevision.codebook_id == cb.id,
            QualCodebookRevision.number == cb.current_revision,
        )
    ).one()
    return cb, rev


def _codebook_out(session: Session, cb: QualCodebook) -> CodebookOut:
    revs = session.scalars(
        select(QualCodebookRevision)
        .where(QualCodebookRevision.codebook_id == cb.id)
        .order_by(QualCodebookRevision.number)
    ).all()
    current = next(r for r in revs if r.number == cb.current_revision)
    return CodebookOut(
        id=cb.id,
        project_id=cb.project_id,
        name=cb.name,
        current_revision=cb.current_revision,
        snapshot=CodebookSnapshot.model_validate(current.snapshot),
        revisions=[CodebookRevisionOut.model_validate(r) for r in revs],
    )


def _latest_docs(session: Session, project_id: str) -> list[QualDocument]:
    sub = (
        select(QualDocument.doc_key, func.max(QualDocument.version_number).label("v"))
        .where(QualDocument.project_id == project_id)
        .group_by(QualDocument.doc_key)
        .subquery()
    )
    return list(
        session.scalars(
            select(QualDocument)
            .join(
                sub,
                (QualDocument.doc_key == sub.c.doc_key) & (QualDocument.version_number == sub.c.v),
            )
            .where(QualDocument.project_id == project_id)
            .order_by(QualDocument.doc_key)
        ).all()
    )


# --- documents ----------------------------------------------------------------------------
@router.post("/projects/{project_id}/documents", response_model=DocumentOut, status_code=201)
def create_document(
    project_id: Id, body: DocumentIn, session: SessionDep, state: StateDep
) -> DocumentOut:
    get_project(session, project_id)
    doc, _ = _store_document(
        session,
        state,
        project_id,
        name=body.name,
        text=body.text,
        external_id=body.external_id,
        attributes=dict(body.attributes),
        source="text",
        source_version=None,
    )
    session.commit()
    return DocumentOut.model_validate(doc)


@router.post(
    "/projects/{project_id}/documents/from-dataset", response_model=ImportReport, status_code=201
)
def documents_from_dataset(
    project_id: Id, body: DocumentsFromDataset, session: SessionDep, state: StateDep
) -> ImportReport:
    """One document per row of an imported (validated) dataset version: transcript text, a
    respondent id and optional attribute columns (demographics).

    The request's write transaction holds the SQLite write lock, so it is kept short: rows are
    read and every new text blob is placed in the store first, under a read-only session, and
    only the metadata rows are written under the lock (a long lock stalls the runner)."""
    with session_scope(state.sessions, write=False) as rs:
        get_project(rs, project_id)
        version, dataset = get_version(rs, body.dataset_version_id)
        if dataset.project_id != project_id:
            raise not_found("dataset version")
        schema = DatasetSchema.model_validate(version.schema_json)
        names = {c.name for c in schema.columns}
        for c in [body.text_column, body.id_column, *body.attribute_columns]:
            if c not in names:
                raise EngineError(
                    "unknown_column", f"Column '{c[:64]}' does not exist.", {"column": c[:64]}
                )
        path = state.store.resolve(get_artifact(rs, version.normalized_artifact_id).locator)
        dataset_name, version_id = dataset.name, version.id
    cols = ", ".join(
        f"CAST({quote_ident(c)} AS VARCHAR)" for c in [body.text_column, body.id_column]
    ) + "".join(f", {quote_ident(c)}" for c in body.attribute_columns)
    staging = state.store.new_staging_dir()
    try:
        ctx = ExecutionContext(staging, state.limits)
        with ctx.connect() as con:
            n = int(
                con.execute(
                    f"SELECT count(*) FROM read_parquet({quote_literal(str(path))})"
                ).fetchall()[0][0]
            )
            if n > MAX_DATASET_DOCS:
                raise EngineError(
                    "too_many_rows",
                    f"At most {MAX_DATASET_DOCS:,} documents per import ({n:,} rows).",
                )
            rows = con.execute(
                f"SELECT {cols} FROM read_parquet({quote_literal(str(path))}, "
                "file_row_number=true) ORDER BY file_row_number"
            ).fetchall()
    finally:
        state.store.remove_staging_dir(staging)
    ids = [r[1].strip() if r[1] else None for r in rows if r[0] and r[0].strip()]
    if any(not i for i in ids):
        raise EngineError(
            "missing_document_id",
            f"Column '{body.id_column}' has empty ids; every document needs one.",
        )
    if len(set(ids)) != len(ids):
        raise EngineError(
            "duplicate_document_id",
            f"Column '{body.id_column}' has duplicate ids; each respondent must appear once.",
        )
    skipped = 0
    items: list[tuple[str, str, str, str, dict[str, Any], str]] = []
    for r in rows:
        text, ext = r[0], r[1]
        if not text or not str(text).strip():
            skipped += 1
            continue
        attrs = {
            c: (v if isinstance(v, str | int | float | bool) or v is None else str(v))
            for c, v in zip(body.attribute_columns, r[2:], strict=True)
        }
        name = f"{dataset_name} · {ext}"[:200]
        validate_text(str(text))
        key = _document_key(name, str(ext))
        items.append((key, name, str(text), str(ext), attrs, sha256_text(str(text))))
    keys = [i[0] for i in items]
    with session_scope(state.sessions, write=False) as rs:
        seen = _latest_documents(rs, project_id, keys)
    blobs: dict[str, StoredBlob] = {}
    for key, _name, text, _ext, attrs, digest in items:
        if digest not in blobs and not _unchanged(seen.get(key), digest, attrs):
            blobs[digest] = _stage_text(state, text)

    # Write transaction: re-read the latest versions under the lock (another request may have
    # added one meanwhile), then insert rows only.
    latest = _latest_documents(session, project_id, keys)
    tally = {"created": 0, "new_version": 0, "unchanged": 0}
    docs: list[QualDocument] = []
    for key, name, text, ext, attrs, digest in items:
        prev = latest.get(key)
        if prev is not None and _unchanged(prev, digest, attrs):
            tally["unchanged"] += 1
            docs.append(prev)
            continue
        blob = blobs.get(digest) or _stage_text(state, text)
        docs.append(
            _record_document(
                session,
                project_id,
                key=key,
                name=name,
                text=text,
                digest=digest,
                blob=blob,
                latest=prev,
                external_id=ext,
                attributes=attrs,
                source="dataset",
                source_version=version_id,
            )
        )
        tally["new_version" if prev else "created"] += 1
    session.flush()
    session.commit()
    return ImportReport(
        created=tally["created"],
        new_versions=tally["new_version"],
        unchanged=tally["unchanged"],
        skipped_empty=skipped,
        documents=[DocumentOut.model_validate(d) for d in docs[:200]],
    )


@router.get("/projects/{project_id}/documents", response_model=Page[DocumentOut])
def list_documents(project_id: Id, session: SessionDep, page: PageParams) -> Page[DocumentOut]:
    get_project(session, project_id)
    docs = _latest_docs(session, project_id)
    return Page(
        items=[DocumentOut.model_validate(d) for d in docs[page.offset : page.offset + page.limit]],
        total=len(docs),
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/documents/{document_id}", response_model=DocumentDetail)
def read_document(document_id: Id, session: SessionDep, state: StateDep) -> DocumentDetail:
    doc = session.get(QualDocument, document_id)
    if doc is None:
        raise not_found("document")
    latest = session.scalar(
        select(func.max(QualDocument.version_number)).where(
            QualDocument.project_id == doc.project_id, QualDocument.doc_key == doc.doc_key
        )
    )
    return DocumentDetail(
        **DocumentOut.model_validate(doc).model_dump(),
        text=_doc_text(session, state, doc),
        is_latest=doc.version_number == latest,
    )


@router.get("/documents/{document_id}/versions", response_model=list[DocumentOut])
def document_versions(document_id: Id, session: SessionDep) -> list[DocumentOut]:
    doc = session.get(QualDocument, document_id)
    if doc is None:
        raise not_found("document")
    rows = session.scalars(
        select(QualDocument)
        .where(QualDocument.project_id == doc.project_id, QualDocument.doc_key == doc.doc_key)
        .order_by(QualDocument.version_number)
    ).all()
    return [DocumentOut.model_validate(d) for d in rows]


# --- codebooks ----------------------------------------------------------------------------
@router.post("/projects/{project_id}/codebooks", response_model=CodebookOut, status_code=201)
def create_codebook(project_id: Id, body: CodebookIn, session: SessionDep) -> CodebookOut:
    get_project(session, project_id)
    validate_codebook(body.snapshot)
    cb = QualCodebook(
        id=new_id(),
        project_id=project_id,
        name=body.name,
        name_key=name_key(body.name),
        current_revision=1,
    )
    session.add(cb)
    try:
        session.flush()
    except IntegrityError as exc:
        raise ApiError(
            409, "codebook_name_conflict", "A codebook with this name already exists."
        ) from exc
    session.add(
        QualCodebookRevision(
            id=new_id(),
            codebook_id=cb.id,
            number=1,
            snapshot=body.snapshot.model_dump(mode="json"),
            notes=["created"],
            note=body.note,
        )
    )
    session.commit()
    return _codebook_out(session, cb)


@router.get("/projects/{project_id}/codebooks", response_model=list[CodebookOut])
def list_codebooks(project_id: Id, session: SessionDep) -> list[CodebookOut]:
    get_project(session, project_id)
    return [
        _codebook_out(session, cb)
        for cb in session.scalars(
            select(QualCodebook)
            .where(QualCodebook.project_id == project_id)
            .order_by(QualCodebook.name_key)
        ).all()
    ]


@router.get("/codebooks/{codebook_id}", response_model=CodebookOut)
def read_codebook(codebook_id: Id, session: SessionDep) -> CodebookOut:
    cb, _ = _codebook(session, codebook_id)
    return _codebook_out(session, cb)


@router.post("/codebooks/{codebook_id}/revisions", response_model=CodebookOut, status_code=201)
def revise_codebook(codebook_id: Id, body: CodebookRevise, session: SessionDep) -> CodebookOut:
    """Every change creates a new revision; earlier revisions are never modified."""
    cb, rev = _codebook(session, codebook_id)
    if body.base_revision != cb.current_revision:
        raise ApiError(
            409,
            "codebook_revision_conflict",
            f"The codebook changed since revision {body.base_revision} "
            f"(now {cb.current_revision}); reload and reapply.",
        )
    notes = validate_codebook(body.snapshot, CodebookSnapshot.model_validate(rev.snapshot))
    if not notes:
        raise ApiError(422, "codebook_unchanged", "No changes to save.")
    cb.current_revision += 1
    session.add(
        QualCodebookRevision(
            id=new_id(),
            codebook_id=cb.id,
            number=cb.current_revision,
            snapshot=body.snapshot.model_dump(mode="json"),
            notes=notes,
            note=body.note,
        )
    )
    session.commit()
    return _codebook_out(session, cb)


# --- annotations ----------------------------------------------------------------------------
def _active_code(
    session: Session, codebook_id: str, code_id: str, project_id: str
) -> tuple[QualCodebook, CodebookSnapshot]:
    cb, rev = _codebook(session, codebook_id)
    if cb.project_id != project_id:
        raise not_found("codebook")
    snap = CodebookSnapshot.model_validate(rev.snapshot)
    code = next((c for c in snap.codes if c.id == code_id), None)
    if code is None or code.retired:
        raise EngineError(
            "invalid_code",
            "The code does not exist or is retired in the current codebook revision.",
        )
    return cb, snap


@router.post("/documents/{document_id}/annotations", response_model=AnnotationOut, status_code=201)
def annotate(
    document_id: Id, body: AnnotationIn, session: SessionDep, state: StateDep
) -> AnnotationOut:
    doc = session.get(QualDocument, document_id)
    if doc is None:
        raise not_found("document")
    cb, _ = _active_code(session, body.codebook_id, body.code_id, doc.project_id)
    quote = check_span(_doc_text(session, state, doc), body.start, body.end, body.quote)
    a = QualAnnotation(
        id=new_id(),
        project_id=doc.project_id,
        document_id=doc.id,
        codebook_id=cb.id,
        code_id=body.code_id,
        codebook_revision=cb.current_revision,
        start=body.start,
        end=body.end,
        quote=quote,
        quote_sha256=sha256_text(quote),
        origin="human",
        status="approved",
        rule=None,
        memo=body.memo,
        coder=body.coder,
        reviewed_at=utcnow(),
    )
    session.add(a)
    session.commit()
    return AnnotationOut.model_validate(a)


@router.get("/documents/{document_id}/annotations", response_model=list[AnnotationOut])
def list_annotations(document_id: Id, session: SessionDep) -> list[AnnotationOut]:
    if session.get(QualDocument, document_id) is None:
        raise not_found("document")
    rows = session.scalars(
        select(QualAnnotation)
        .where(QualAnnotation.document_id == document_id)
        .order_by(QualAnnotation.start, QualAnnotation.created_at)
    ).all()
    return [AnnotationOut.model_validate(a) for a in rows]


@router.post("/annotations/{annotation_id}/review", response_model=AnnotationOut)
def review_annotation(annotation_id: Id, body: Review, session: SessionDep) -> AnnotationOut:
    """Suggestions: approve or reject. Approved human codes: retract (kept for audit)."""
    a = session.get(QualAnnotation, annotation_id)
    if a is None:
        raise not_found("annotation")
    allowed = {"suggested": {"approved", "rejected"}, "approved": {"retracted"}}
    if body.status not in allowed.get(a.status, set()):
        raise ApiError(
            409,
            "invalid_transition",
            f"An annotation in state '{a.status}' cannot become '{body.status}'.",
        )
    if body.status == "approved":
        _active_code(session, a.codebook_id, a.code_id, a.project_id)
    a.status = body.status
    a.coder = body.coder
    a.reviewed_at = utcnow()
    session.commit()
    return AnnotationOut.model_validate(a)


@router.post(
    "/documents/{document_id}/suggestions", response_model=list[AnnotationOut], status_code=201
)
def make_suggestions(
    document_id: Id, body: SuggestIn, session: SessionDep, state: StateDep
) -> list[AnnotationOut]:
    if not body.consent:
        raise ApiError(
            422,
            "consent_required",
            "Machine suggestions are opt-in: set consent to true. They are local keyword "
            "rules and need human review.",
        )
    doc = session.get(QualDocument, document_id)
    if doc is None:
        raise not_found("document")
    cb, rev = _codebook(session, body.codebook_id)
    if cb.project_id != doc.project_id:
        raise not_found("codebook")
    snap = CodebookSnapshot.model_validate(rev.snapshot)
    existing = {
        (a.code_id, a.start, a.end)
        for a in session.scalars(
            select(QualAnnotation).where(
                QualAnnotation.document_id == doc.id, QualAnnotation.codebook_id == cb.id
            )
        ).all()
    }
    out = []
    for s in suggest(_doc_text(session, state, doc), snap):
        if (s.code_id, s.start, s.end) in existing:
            continue
        a = QualAnnotation(
            id=new_id(),
            project_id=doc.project_id,
            document_id=doc.id,
            codebook_id=cb.id,
            code_id=s.code_id,
            codebook_revision=cb.current_revision,
            start=s.start,
            end=s.end,
            quote=s.quote,
            quote_sha256=sha256_text(s.quote),
            origin="machine",
            status="suggested",
            rule=s.rule,
            memo="",
            coder="keyword-rules",
        )
        session.add(a)
        out.append(a)
    session.commit()
    return [AnnotationOut.model_validate(a) for a in out]


# --- memos ----------------------------------------------------------------------------
@router.post("/projects/{project_id}/memos", response_model=MemoOut, status_code=201)
def create_memo(project_id: Id, body: MemoIn, session: SessionDep) -> MemoOut:
    get_project(session, project_id)
    if body.document_id:
        d = session.get(QualDocument, body.document_id)
        if d is None or d.project_id != project_id:
            raise not_found("document")
    if body.codebook_id:
        cb, rev = _codebook(session, body.codebook_id)
        if cb.project_id != project_id:
            raise not_found("codebook")
        if body.code_id and body.code_id not in {c["id"] for c in rev.snapshot["codes"]}:
            raise EngineError("invalid_code", "The code does not exist in this codebook.")
    elif body.code_id:
        raise EngineError("invalid_code", "A memo about a code needs its codebook.")
    m = QualMemo(
        id=new_id(),
        project_id=project_id,
        text=body.text,
        document_id=body.document_id,
        codebook_id=body.codebook_id,
        code_id=body.code_id,
    )
    session.add(m)
    session.commit()
    return MemoOut.model_validate(m)


@router.get("/projects/{project_id}/memos", response_model=list[MemoOut])
def list_memos(
    project_id: Id,
    session: SessionDep,
    document_id: Annotated[str | None, Query(pattern=UUID_PATTERN)] = None,
) -> list[MemoOut]:
    where = [QualMemo.project_id == project_id]
    if document_id:
        where.append(QualMemo.document_id == document_id)
    return [
        MemoOut.model_validate(m)
        for m in session.scalars(
            select(QualMemo).where(*where).order_by(QualMemo.created_at.desc())
        ).all()
    ]


# --- analysis and exports ------------------------------------------------------------------
def _approved_current(
    session: Session, cb: QualCodebook
) -> tuple[list[QualDocument], list[QualAnnotation], dict[str, int]]:
    """Approved annotations on the latest version of each document (older versions counted)."""
    docs = _latest_docs(session, cb.project_id)
    latest_ids = {d.id for d in docs}
    rows = session.scalars(
        select(QualAnnotation).where(
            QualAnnotation.codebook_id == cb.id, QualAnnotation.status == "approved"
        )
    ).all()
    current = [a for a in rows if a.document_id in latest_ids]
    excluded = {
        "approved_on_older_document_versions": len(rows) - len(current),
        "suggested_not_reviewed": int(
            session.scalar(
                select(func.count())
                .select_from(QualAnnotation)
                .where(QualAnnotation.codebook_id == cb.id, QualAnnotation.status == "suggested")
            )
            or 0
        ),
    }
    return docs, current, excluded


@router.get("/codebooks/{codebook_id}/analysis", response_model=AnalysisOut)
def analyse(
    codebook_id: Id,
    session: SessionDep,
    unit: Annotated[str, Query(pattern="^(document|overlap)$")] = "document",
    attribute: Annotated[str | None, Query(max_length=128)] = None,
) -> AnalysisOut:
    cb, rev = _codebook(session, codebook_id)
    snap = CodebookSnapshot.model_validate(rev.snapshot)
    docs, ann, excluded = _approved_current(session, cb)
    codes = [c for c in snap.codes if not c.retired]
    ids = [c.id for c in codes]
    excluded["approved_on_retired_codes"] = sum(a.code_id not in ids for a in ann)
    ann = [a for a in ann if a.code_id in ids]
    rows = [
        {"document_id": a.document_id, "code_id": a.code_id, "start": a.start, "end": a.end}
        for a in ann
    ]
    levels: list[str] = []
    xt: list[list[Any]] = []
    if attribute:
        levels, xt = crosstab_by_attribute(
            rows, [{"id": d.id, "attributes": d.attributes} for d in docs], ids, attribute
        )
    return AnalysisOut(
        codes=[{"id": c.id, "path": code_path(snap, c.id)} for c in codes],
        unit=unit,
        matrix=cooccurrence(rows, ids, "document" if unit == "document" else "overlap"),
        attribute=attribute,
        levels=levels,
        crosstab=xt,
        documents=len(docs),
        approved_annotations=len(ann),
        excluded=excluded,
    )


@router.get(
    "/codebooks/{codebook_id}/export",
    response_class=Response,
    responses={200: {"content": {"text/csv": {}, "application/json": {}}}},
)
def export(
    codebook_id: Id,
    session: SessionDep,
    state: StateDep,
    format: Annotated[
        str, Query(pattern="^(codebook_csv|codebook_json|annotations_csv|annotations_json)$")
    ] = "annotations_csv",
    include: Annotated[str, Query(pattern="^(approved|all)$")] = "approved",
) -> Response:
    """Exports re-check every quote against the stored immutable text before writing."""
    cb, rev = _codebook(session, codebook_id)
    snap = CodebookSnapshot.model_validate(rev.snapshot)
    stem = f"axiom-codebook-{cb.id[:8]}-r{cb.current_revision}"
    if format.startswith("codebook"):
        if format == "codebook_csv":
            body, media, name = codebook_csv(snap), "text/csv", f"{stem}.csv"
        else:
            revs = session.scalars(
                select(QualCodebookRevision)
                .where(QualCodebookRevision.codebook_id == cb.id)
                .order_by(QualCodebookRevision.number)
            ).all()
            body = json.dumps(
                {
                    "codebook": cb.name,
                    "current_revision": cb.current_revision,
                    "revisions": [
                        {
                            "number": r.number,
                            "notes": r.notes,
                            "note": r.note,
                            "snapshot": r.snapshot,
                            "created_at": r.created_at.isoformat(),
                        }
                        for r in revs
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
            media, name = "application/json", f"{stem}.json"
    else:
        where = [QualAnnotation.codebook_id == cb.id]
        if include == "approved":
            where.append(QualAnnotation.status == "approved")
        anns = session.scalars(
            select(QualAnnotation)
            .where(*where)
            .order_by(QualAnnotation.document_id, QualAnnotation.start)
        ).all()
        docs = {
            d.id: d
            for d in session.scalars(
                select(QualDocument).where(QualDocument.id.in_({a.document_id for a in anns}))
            ).all()
        }
        texts: dict[str, str] = {}
        rows = []
        for a in anns:
            d = docs[a.document_id]
            text = texts.setdefault(d.id, _doc_text(session, state, d))
            check_span(text, a.start, a.end, a.quote)  # evidence still resolves to the exact text
            rows.append(
                {
                    "id": a.id,
                    "document_id": d.id,
                    "external_id": d.external_id,
                    "document_version": d.version_number,
                    "document_sha256": d.sha256,
                    "code_id": a.code_id,
                    "code_path": code_path(snap, a.code_id),
                    "start": a.start,
                    "end": a.end,
                    "quote": a.quote,
                    "quote_sha256": a.quote_sha256,
                    "origin": a.origin,
                    "status": a.status,
                    "codebook_revision": a.codebook_revision,
                    "memo": a.memo,
                }
            )
        if format == "annotations_csv":
            body, media, name = annotations_csv(rows), "text/csv", f"{stem}-annotations.csv"
        else:
            body, media, name = (
                json.dumps(
                    {
                        "codebook": cb.name,
                        "revision": cb.current_revision,
                        "offsets": "Unicode code points into the stored document text",
                        "annotations": rows,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                "application/json",
                f"{stem}-annotations.json",
            )
    return Response(
        content=body,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/codebooks/{codebook_id}/mixed-join", response_model=MixedOut, status_code=201)
def mixed(codebook_id: Id, body: MixedIn, session: SessionDep, state: StateDep) -> MixedOut:
    """Per-respondent approved code counts joined to a dataset on an explicit key; the output
    is a new immutable dataset version; unmatched keys on both sides are reported."""
    cb, rev = _codebook(session, codebook_id)
    snap = CodebookSnapshot.model_validate(rev.snapshot)
    version, dataset = get_version(session, body.dataset_version_id)
    if dataset.project_id != cb.project_id:
        raise not_found("dataset version")
    schema = DatasetSchema.model_validate(version.schema_json)
    if body.key_column not in {c.name for c in schema.columns}:
        raise EngineError("unknown_column", f"Column '{body.key_column[:64]}' does not exist.")
    docs, ann, _ = _approved_current(session, cb)
    key_of = {d.id: d.doc_key for d in docs}
    counts = counts_by_key(
        [{"document_id": a.document_id, "code_id": a.code_id} for a in ann], key_of
    )
    paths = {c.id: code_path(snap, c.id) for c in snap.codes if not c.retired}
    src = state.store.resolve(get_artifact(session, version.normalized_artifact_id).locator)
    staging = state.store.new_staging_dir()
    try:
        ctx = ExecutionContext(staging, state.limits)
        out = staging / "joined.parquet"
        report = mixed_join(
            src,
            body.key_column,
            counts,
            paths,
            out=out,
            ctx=ctx,
            existing_columns=[c.name for c in schema.columns],
        )
        out_schema = parquet_schema(out, ctx)
        art = add_artifact(
            session,
            state.store,
            project_id=cb.project_id,
            path=out,
            kind="normalized_snapshot",
            media_type="application/vnd.apache.parquet",
            run_id=None,
        )
    finally:
        state.store.remove_staging_dir(staging)
    name = f"Coded · {cb.name}"[:100] + f" · {dataset.name}"[:18]
    target = session.scalar(
        select(Dataset).where(
            Dataset.project_id == cb.project_id, Dataset.name_key == name_key(name)
        )
    )
    if target is None:
        target = Dataset(id=new_id(), project_id=cb.project_id, name=name, name_key=name_key(name))
        session.add(target)
        session.flush()
    n = session.scalar(
        select(func.max(DatasetVersion.version_number)).where(
            DatasetVersion.dataset_id == target.id
        )
    )
    env = environment_fingerprint()
    now = utcnow()
    run = Run(
        id=new_id(),
        project_id=cb.project_id,
        kind="qualitative.mixed_join",
        status="succeeded",
        parameters=body.model_dump(),
        input_manifest={
            "codebook_id": cb.id,
            "codebook_revision": cb.current_revision,
            "dataset_version_id": version.id,
            "digest": version.digest,
        },
        environment=env,
        environment_hash=environment_hash(env),
        started_at=now,
        finished_at=now,
    )
    session.add(run)
    session.flush()
    v = DatasetVersion(
        id=new_id(),
        dataset_id=target.id,
        version_number=int(n or 0) + 1,
        parent_version_id=target.latest_version_id,
        upload_id=None,
        raw_artifact_id=art.id,
        normalized_artifact_id=art.id,
        digest=art.digest,
        schema_json=out_schema.model_dump(mode="json"),
        row_count=report.output_rows,
        rejected_line_count=0,
        source_format="mixed_join",
        import_options={
            "codebook_id": cb.id,
            "codebook_revision": cb.current_revision,
            "dataset_version_id": version.id,
            "key_column": body.key_column,
            "report": report.model_dump(mode="json"),
        },
        warnings=(
            [
                {
                    "code": "unmatched_documents",
                    "message": f"{report.unmatched_documents_total} documents have no matching row",
                }
            ]
            if report.unmatched_documents_total
            else []
        ),
        import_run_id=run.id,
    )
    session.add(v)
    session.flush()
    target.latest_version_id = v.id
    profile = ProfileConfig().model_dump()
    jobq.enqueue(
        session,
        project_id=cb.project_id,
        kind="dataset.profile",
        payload={"dataset_version_id": v.id, "config": profile},
        parameters=profile,
        input_manifest={"dataset_version_id": v.id, "digest": art.digest},
    )
    session.commit()
    return MixedOut(report=report, dataset_id=target.id, dataset_version_id=v.id)

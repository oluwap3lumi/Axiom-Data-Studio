"""Render a report and store it immutably (shared by the API route and the runner job)."""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from axiom_api.persistence.db import new_id
from axiom_api.persistence.models import Report, ReportRender
from axiom_api.services.catalog import add_artifact
from axiom_api.services.reports import ReportDefinition, content_hash, render, to_csv, to_html
from axiom_engine.storage.local import LocalArtifactStore


def render_and_store(
    session: Session, store: LocalArtifactStore, report: Report, *, run_id: str | None = None
) -> ReportRender:
    definition = ReportDefinition.model_validate(report.definition)
    render_id = new_id()
    doc = render(
        session, store, report.project_id, definition, render_id=render_id, report_id=report.id
    )
    staging = store.new_staging_dir()
    try:
        files = {
            "json": (
                staging / "report.json",
                json.dumps(doc, ensure_ascii=False, indent=1),
                "application/json",
            ),
            "html": (staging / "report.html", to_html(doc), "text/html"),
            "csv": (staging / "claims.csv", to_csv(doc), "text/csv"),
        }
        ids = {}
        for key, (path, text, media) in files.items():
            path.write_text(text, encoding="utf-8")
            ids[key] = add_artifact(
                session,
                store,
                project_id=report.project_id,
                path=path,
                kind=f"report_{key}",
                media_type=media,
                run_id=run_id,
            ).id
    finally:
        store.remove_staging_dir(staging)
    claims = sum(
        len(s.get("claims", [])) + sum(len(r) for t in s.get("tables", []) for r in t["rows"])
        for s in doc["sections"]
    )
    rec = ReportRender(
        id=render_id,
        report_id=report.id,
        run_id=run_id,
        definition=report.definition,
        content_sha256=content_hash(doc),
        claims=claims,
        evidence=len(doc["evidence"]),
        json_artifact_id=ids["json"],
        html_artifact_id=ids["html"],
        csv_artifact_id=ids["csv"],
    )
    session.add(rec)
    session.flush()
    return rec

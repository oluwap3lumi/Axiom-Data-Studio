"""Artifact download (checksum-verified, safe Content-Disposition)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from axiom_api.errors import ApiError
from axiom_api.routes.deps import UUID_PATTERN
from axiom_api.services.catalog import get_artifact
from axiom_api.state import AppState, get_session, get_state

router = APIRouter(tags=["artifacts"])

EXTENSIONS = {
    "application/vnd.apache.parquet": "parquet",
    "application/json": "json",
    "text/csv": "csv",
    "text/html": "html",
    "text/plain": "txt",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
}


@router.get(
    "/artifacts/{artifact_id}/download",
    response_class=FileResponse,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
def download_artifact(
    artifact_id: Annotated[str, Path(pattern=UUID_PATTERN)],
    session: Annotated[Session, Depends(get_session)],
    state: Annotated[AppState, Depends(get_state)],
) -> FileResponse:
    artifact = get_artifact(session, artifact_id)
    if artifact.kind == "model":
        # Serialized models are executable (pickle); they stay inside the workspace that
        # signed them. Share the model card, metrics and predictions instead.
        raise ApiError(
            403,
            "model_download_disabled",
            "Model files are not downloadable; export the model card or predictions instead.",
        )
    path = state.store.resolve(artifact.locator)
    if not state.store.verify(artifact.locator, artifact.digest):
        raise ApiError(500, "artifact_corrupt", "The artifact failed checksum verification.")
    ext = EXTENSIONS.get(artifact.media_type, "bin")
    filename = f"axiom-{artifact.kind}-{artifact.id[:8]}.{ext}"
    return FileResponse(
        path,
        media_type=artifact.media_type,
        filename=filename,
        headers={
            "X-Content-Digest": artifact.digest,
            "X-Content-Type-Options": "nosniff",
            # Exported HTML is static; forbid scripts/resources even if opened in a browser.
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        },
    )

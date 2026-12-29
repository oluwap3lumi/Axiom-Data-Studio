"""Signed outputs (P8.5): the deployment's public key, stored artifact signatures and their
verification. See ADR-017 and ``axiom_api.signing``."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel
from sqlalchemy.orm import Session

from axiom_api import signing
from axiom_api.errors import ApiError
from axiom_api.persistence.models import ArtifactSignature
from axiom_api.routes.deps import UUID_PATTERN
from axiom_api.services.catalog import get_artifact
from axiom_api.state import AppState, get_session, get_state

router = APIRouter(tags=["signatures"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]


class SigningKeyOut(BaseModel):
    algorithm: str
    key_id: str
    public_key: str
    trusted_key_ids: list[str]


class SignatureCheck(BaseModel):
    """``verified`` needs all three: a valid signature, a trusted key and matching content."""

    artifact_id: str
    signed: bool
    verified: bool
    signature_valid: bool = False
    key_trusted: bool = False
    content_matches: bool = False
    key_id: str | None = None
    signed_at: str | None = None
    reason: str | None = None


def check_artifact(session: Session, state: AppState, artifact_id: str) -> SignatureCheck:
    art = get_artifact(session, artifact_id)
    result = signing.verify_artifact(session, state.settings, state.store, art)
    return SignatureCheck(artifact_id=art.id, **result)


@router.get("/signing-key", response_model=SigningKeyOut)
def signing_key(state: StateDep) -> SigningKeyOut:
    """The public half of the deployment key, to verify downloads outside Axiom."""
    signer = signing.load_signer(state.settings)
    return SigningKeyOut(
        algorithm="ed25519",
        key_id=signer.key_id,
        public_key=signer.public_b64,
        trusted_key_ids=sorted(signing.trusted_keys(state.settings)),
    )


@router.get("/artifacts/{artifact_id}/signature")
def artifact_signature(artifact_id: Id, session: SessionDep) -> dict[str, Any]:
    """The stored envelope; save it next to the download as ``<file>.sig.json``."""
    art = get_artifact(session, artifact_id)
    row = session.get(ArtifactSignature, art.id)
    if row is None:
        raise ApiError(404, "signature_not_found", "This artifact is not signed.")
    return dict(row.envelope)


@router.get("/artifacts/{artifact_id}/verification", response_model=SignatureCheck)
def artifact_verification(artifact_id: Id, session: SessionDep, state: StateDep) -> SignatureCheck:
    """Re-read the stored bytes, recompute the sha256 and check the signature."""
    return check_artifact(session, state, artifact_id)

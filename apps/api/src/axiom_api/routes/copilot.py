"""Optional AI copilot (P7.3). Off unless AXIOM_AI_PROVIDER is set."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, true
from sqlalchemy.orm import Session

from axiom_api.copilot import service
from axiom_api.copilot.ledger import segments
from axiom_api.copilot.providers import Provider, make_provider
from axiom_api.copilot.tools import tool_definitions
from axiom_api.errors import ApiError
from axiom_api.persistence.models import CopilotAction, CopilotConversation, CopilotMessage
from axiom_api.routes.deps import UUID_PATTERN, AccessDep
from axiom_api.services.catalog import get_project
from axiom_api.state import AppState, get_session, get_state

router = APIRouter(tags=["copilot"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]


def current_provider(state: AppState) -> Provider | None:
    if state.ai_provider is None:
        state.ai_provider = make_provider(state.settings)
    provider: Provider | None = state.ai_provider
    return provider


class CopilotStatus(BaseModel):
    enabled: bool
    provider: str | None = None
    title: str | None = None
    model: str | None = None
    external: bool = False
    destination: str | None = None
    max_tokens: int
    max_cost_usd: float | None = Field(None, description="Null when the model's price is unknown")
    note: str


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consent: Literal[True] = Field(description="The user agrees to send messages and metadata")
    destination: str = Field(max_length=253, description="The destination the user agreed to")
    share_results: bool = Field(False, description="Send result values without asking each time")


class CopilotText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field("", max_length=8000, description="May be empty to deliver decisions only")


class CopilotSegment(BaseModel):
    type: Literal["text", "claim", "user_number", "withheld"]
    text: str
    claim: dict[str, Any] | None = None


class CopilotEntry(BaseModel):
    seq: int
    kind: Literal["user", "assistant", "tools", "notice"]
    segments: list[CopilotSegment]
    tools: list[str]
    code: str | None
    created_at: dt.datetime


class CopilotActionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    tool: str
    kind: Literal["change", "share"]
    summary: str
    args: dict[str, Any]
    payload: dict[str, Any] | None
    status: Literal["pending", "executed", "rejected", "failed"]
    result: dict[str, Any] | None
    delivered: bool
    created_at: dt.datetime
    decided_at: dt.datetime | None


class ConversationSummary(BaseModel):
    id: str
    title: str
    created_at: dt.datetime


class ConversationOut(BaseModel):
    id: str
    project_id: str
    provider: str
    model: str
    destination: str
    share_results: bool
    busy: bool
    tokens_in: int
    tokens_out: int
    cost_usd: float | None = Field(description="Estimate at list prices")
    entries: list[CopilotEntry]
    actions: list[CopilotActionOut]


class CopilotTransmissions(BaseModel):
    destination: str
    system: str
    tools: list[dict[str, Any]]
    messages: list[dict[str, Any]]


OFF_NOTE = "The AI copilot is off. Everything else in Axiom works without it. To turn it on, set AXIOM_AI_PROVIDER=anthropic and restart Axiom."


@router.get("/copilot/status", response_model=CopilotStatus)
def copilot_status(state: StateDep) -> CopilotStatus:
    cfg, provider = state.settings, current_provider(state)
    if provider is None:
        return CopilotStatus(enabled=False, max_tokens=cfg.ai_max_tokens, note=OFF_NOTE)
    i = provider.info
    priced = service.cost_usd(cfg, provider, 0, 0) is not None
    return CopilotStatus(
        enabled=True,
        provider=i.name,
        title=i.title,
        model=i.model,
        external=i.external,
        destination=i.destination,
        max_tokens=cfg.ai_max_tokens,
        max_cost_usd=cfg.ai_max_cost_usd if priced else None,
        note="Sent: your messages, and the names, types, row counts and titles of datasets, workflows and results. Result values and raw rows are sent only when you approve them.",
    )


def _entry(m: CopilotMessage, messages: list[CopilotMessage]) -> CopilotEntry:
    parts: list[dict[str, Any]] = []
    if m.kind == "assistant":
        ledger = service.ledger_until(messages, m.seq)
        for b in m.content:
            if b.get("type") == "text":
                parts += segments(b["text"], ledger)
    elif m.kind != "tools":
        parts = [
            {"type": "text", "text": b["text"]}
            for b in m.content
            if not b["text"].startswith(service.EVENT)
        ]
    return CopilotEntry(
        seq=m.seq,
        kind=m.kind,
        segments=[CopilotSegment(**p) for p in parts],
        tools=[str(b["name"]) for b in m.content if b.get("type") == "tool_use"],
        code=m.content[0].get("code") if m.kind == "notice" else None,
        created_at=m.created_at,
    )


def _out(state: AppState, conv_id: str) -> ConversationOut:
    provider = current_provider(state)
    with state.sessions() as s:
        conv = service.get_conversation(s, conv_id)
        messages = service.messages_of(s, conv_id)
        actions = s.scalars(
            select(CopilotAction)
            .where(CopilotAction.conversation_id == conv_id)
            .order_by(CopilotAction.created_at)
        ).all()
        cost = None
        if provider is not None and provider.info.model == conv.model:
            cost = service.cost_usd(state.settings, provider, conv.tokens_in, conv.tokens_out)
        return ConversationOut(
            id=conv.id,
            project_id=conv.project_id,
            provider=conv.provider,
            model=conv.model,
            destination=conv.destination,
            share_results=conv.share_results,
            busy=conv.busy_since is not None,
            tokens_in=conv.tokens_in,
            tokens_out=conv.tokens_out,
            cost_usd=cost,
            entries=[_entry(m, messages) for m in messages],
            actions=[CopilotActionOut.model_validate(a) for a in actions],
        )


@router.post(
    "/projects/{project_id}/copilot/conversations", response_model=ConversationOut, status_code=201
)
def create_conversation(
    project_id: Id,
    body: ConversationCreate,
    session: SessionDep,
    state: StateDep,
    access: AccessDep,
) -> ConversationOut:
    get_project(session, project_id)
    provider = current_provider(state)
    if provider is None:
        raise ApiError(409, "ai_disabled", OFF_NOTE)
    if body.destination != provider.info.destination:
        raise ApiError(409, "ai_provider_changed", "The AI provider changed. Reload the page.")
    conv = CopilotConversation(
        project_id=project_id,
        provider=provider.info.name,
        model=provider.info.model,
        destination=provider.info.destination,
        share_results=body.share_results,
        user_id=access.principal.user_id,
    )
    session.add(conv)
    session.commit()
    return _out(state, conv.id)


@router.get(
    "/projects/{project_id}/copilot/conversations", response_model=list[ConversationSummary]
)
def list_conversations(
    project_id: Id, session: SessionDep, access: AccessDep
) -> list[ConversationSummary]:
    get_project(session, project_id)
    out = []
    for c in session.scalars(
        select(CopilotConversation)
        .where(
            CopilotConversation.project_id == project_id,
            # Server mode: each person sees only their own conversations.
            CopilotConversation.user_id == access.principal.user_id
            if not access.principal.local
            else true(),
        )
        .order_by(CopilotConversation.created_at.desc())
        .limit(50)
    ).all():
        first = next((m for m in service.messages_of(session, c.id) if m.kind == "user"), None)
        title = first.content[-1]["text"][:80] if first else "New conversation"
        out.append(ConversationSummary(id=c.id, title=title, created_at=c.created_at))
    return out


@router.get("/copilot/conversations/{conversation_id}", response_model=ConversationOut)
def read_conversation(conversation_id: Id, state: StateDep) -> ConversationOut:
    return _out(state, conversation_id)


@router.get("/copilot/conversations/{conversation_id}/sent", response_model=CopilotTransmissions)
def read_sent(conversation_id: Id, session: SessionDep) -> CopilotTransmissions:
    """The full content of the conversation as sent to the provider (raw, unfiltered)."""
    conv = service.get_conversation(session, conversation_id)
    return CopilotTransmissions(
        destination=conv.destination,
        system=service.SYSTEM,
        tools=tool_definitions(),
        messages=service.to_provider(service.messages_of(session, conv.id)),
    )


@router.post("/copilot/conversations/{conversation_id}/messages", response_model=ConversationOut)
def send_message(conversation_id: Id, body: CopilotText, state: StateDep) -> ConversationOut:
    service.send(state, current_provider(state), conversation_id, body.text)
    return _out(state, conversation_id)


@router.post("/copilot/actions/{action_id}/approve", response_model=ConversationOut)
def approve_action(action_id: Id, state: StateDep) -> ConversationOut:
    return _out(state, service.decide(state, current_provider(state), action_id, approve=True))


@router.post("/copilot/actions/{action_id}/reject", response_model=ConversationOut)
def reject_action(action_id: Id, state: StateDep) -> ConversationOut:
    return _out(state, service.decide(state, current_provider(state), action_id, approve=False))

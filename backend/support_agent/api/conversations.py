"""The tenant's conversations, read-only for now (the inbox comes in Phase 7).

Nothing here mentions tenant_id: the session from get_db is already limited to the
token's tenant, so another tenant's conversation simply doesn't exist for this request.
"""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from support_agent.api.deps import Checkpointer, TenantDb, require
from support_agent.api.errors import NotFound
from support_agent.auth.permissions import Permission
from support_agent.checkpoints import thread_id_for
from support_agent.db.models import (
    AgentRunStatus,
    Conversation,
    ConversationStatus,
    MessageSender,
    User,
)

router = APIRouter(prefix="/conversations", tags=["conversations"])

CanRead = Annotated[User, Depends(require(Permission.READ_CONVERSATIONS))]


class CustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)  # build from ORM objects

    id: uuid.UUID
    email: str
    name: str | None


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sender: MessageSender
    author_user_id: uuid.UUID | None
    content: str
    created_at: datetime


class ConversationSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    subject: str | None
    status: ConversationStatus
    customer: CustomerOut
    assigned_user_id: uuid.UUID | None
    last_message_at: datetime
    created_at: datetime


class AgentRunOut(BaseModel):
    """One agent run (Step 5.1): queued by the api, run by the worker."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    trigger_message_id: uuid.UUID | None
    status: AgentRunStatus
    error: str | None
    input_tokens: int
    output_tokens: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class ConversationDetail(ConversationSummary):
    messages: list[MessageOut]
    agent_runs: list[AgentRunOut]


@router.get("", responses={401: {"description": "Not logged in"}})
async def list_conversations(
    _: CanRead, db: TenantDb, limit: Annotated[int, Query(ge=1, le=100)] = 50
) -> list[ConversationSummary]:
    """Most recent first. (Proper paging comes with the inbox in Phase 7.)"""
    rows = await db.scalars(
        select(Conversation)
        .options(selectinload(Conversation.customer))
        .order_by(Conversation.last_message_at.desc(), Conversation.id)
        .limit(limit)
    )
    return [ConversationSummary.model_validate(c) for c in rows]


@router.get(
    "/{conversation_id}",
    responses={401: {"description": "Not logged in"}, 404: {"description": "No such conversation"}},
)
async def get_conversation(
    conversation_id: uuid.UUID, _: CanRead, db: TenantDb
) -> ConversationDetail:
    conversation = await db.scalar(
        select(Conversation)
        .where(Conversation.id == conversation_id)
        .options(
            selectinload(Conversation.customer),
            selectinload(Conversation.messages),
            selectinload(Conversation.agent_runs),
        )
    )
    if conversation is None:
        # 404, not 403, also for another tenant's conversation: a 403 would confirm the id
        # exists somewhere.
        raise NotFound("conversation_not_found", f"No conversation {conversation_id}")
    return ConversationDetail.model_validate(conversation)


class StepOut(BaseModel):
    """One saved checkpoint of an agent run (Step 5.2), for the trace view (Phase 7.2)."""

    agent_run_id: uuid.UUID
    # Who the step belongs to: "main" (triage, merge, supervisor), a department
    # ("billing"), or a worker inside one ("billing/payments").
    agent: str
    step: int  # -1 is the input, then 0, 1, 2... within that agent
    source: str  # "input": the start; "loop": after a step ran
    changed: list[str]  # the state keys this step wrote
    next: list[str]  # the nodes that run next (those started by Send show up as agents)
    written_at: datetime


INTERNAL = ("branch:to:", "__")  # LangGraph's own channels, not our state keys


def agent_label(namespace: str) -> str:
    """`billing:<task id>|payments:<task id>` -> `billing/payments`; `` -> `main`."""
    names = [part.split(":")[0] for part in namespace.split("|") if part]
    return "/".join(names) or "main"


@router.get(
    "/{conversation_id}/steps",
    responses={401: {"description": "Not logged in"}, 404: {"description": "No such conversation"}},
)
async def list_steps(
    conversation_id: uuid.UUID, _: CanRead, db: TenantDb, saver: Checkpointer
) -> list[StepOut]:
    """Every checkpoint of every agent run in the conversation, in the order written.
    The runs come through the tenant session, and each thread id is built from the run's
    own tenant, so another tenant's saved state can't be listed."""
    conversation = await db.scalar(
        select(Conversation)
        .where(Conversation.id == conversation_id)
        .options(selectinload(Conversation.agent_runs))
    )
    if conversation is None:
        raise NotFound("conversation_not_found", f"No conversation {conversation_id}")
    steps: list[StepOut] = []
    for run in conversation.agent_runs:  # oldest first
        config = {"configurable": {"thread_id": thread_id_for(run.tenant_id, run.id)}}
        saved = [t async for t in saver.alist(config)]  # type: ignore[arg-type]
        for t in sorted(saved, key=lambda t: t.checkpoint["ts"]):
            updated = t.checkpoint.get("updated_channels") or []
            steps.append(
                StepOut(
                    agent_run_id=run.id,
                    agent=agent_label(t.config["configurable"].get("checkpoint_ns", "")),
                    step=t.metadata.get("step", 0),
                    source=t.metadata.get("source", ""),
                    changed=[c for c in updated if not c.startswith(INTERNAL)],
                    next=[
                        c.removeprefix("branch:to:") for c in updated if c.startswith("branch:to:")
                    ],
                    written_at=datetime.fromisoformat(t.checkpoint["ts"]),
                )
            )
    return steps

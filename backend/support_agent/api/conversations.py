"""The tenant's conversations: the inbox, one conversation, its steps, trace and live
events. Acting on a conversation (take over, reply, hand back) is in handling.py.

Nothing here mentions tenant_id: the session from get_db is already limited to the
token's tenant, so another tenant's conversation simply doesn't exist for this request.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from support_agent.api.deps import Checkpointer, Events, TenantDb, require
from support_agent.api.errors import NotFound
from support_agent.auth.permissions import Permission
from support_agent.checkpoints import thread_id_for
from support_agent.db.models import (
    AgentRunStatus,
    Conversation,
    ConversationStatus,
    Message,
    MessageSender,
    TraceSpan,
    User,
)
from support_agent.events import agent_label, inbox_key_for, stream_key_for

router = APIRouter(prefix="/conversations", tags=["conversations"])

CanRead = Annotated[User, Depends(require(Permission.READ_CONVERSATIONS))]
# Decide approvals, take over, reply, hand back, resolve (Steps 6.2 and 7.3, D-043).
CanHandle = Annotated[User, Depends(require(Permission.HANDLE_CONVERSATIONS))]


class StaffRef(BaseModel):
    """A staff member, as other staff see them."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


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
    author: StaffRef | None = None  # who wrote a staff message (Step 7.3)
    content: str
    created_at: datetime
    # A customer message that looked like an attempt to manipulate the agents (Step 6.3).
    flag_reason: str | None
    flagged_at: datetime | None


class ConversationSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    subject: str | None
    status: ConversationStatus
    customer: CustomerOut
    assigned_user_id: uuid.UUID | None
    # Who took it over (Step 7.3). None while human_handling: the agents handed it over
    # and nobody has claimed it yet.
    assigned_user: StaffRef | None
    last_message_at: datetime
    created_at: datetime
    # Has a message flagged as suspicious (Step 6.3), for the inbox's badge (Step 7.2).
    # Filled in by the list; False in a conversation's own detail, which shows each flag.
    flagged: bool = False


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
    _: CanRead,
    db: TenantDb,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    flagged: bool = False,
    status: Annotated[list[ConversationStatus] | None, Query()] = None,
) -> list[ConversationSummary]:
    """Most recent first. `flagged=true`: only those with a message flagged as suspicious
    (Step 6.3). `status` (repeat it for several): only those statuses (Step 7.2). The
    inbox shows the latest 50; paging can come when a tenant needs it."""
    query = select(Conversation).options(
        selectinload(Conversation.customer), selectinload(Conversation.assigned_user)
    )
    if status:
        query = query.where(Conversation.status.in_(status))
    if flagged:
        query = query.where(Conversation.messages.any(Message.flag_reason.is_not(None)))
    rows = list(
        await db.scalars(
            query.order_by(Conversation.last_message_at.desc(), Conversation.id).limit(limit)
        )
    )
    flagged_ids = set(
        await db.scalars(
            select(Message.conversation_id)
            .where(
                Message.conversation_id.in_([c.id for c in rows]),
                Message.flag_reason.is_not(None),
            )
            .distinct()
        )
    )
    return [
        ConversationSummary.model_validate(c).model_copy(update={"flagged": c.id in flagged_ids})
        for c in rows
    ]


# Declared before /{conversation_id}, so "events" is never read as a conversation id.
@router.get(
    "/events",
    response_class=EventSourceResponse,
    responses={401: {"description": "Not logged in"}},
)
async def stream_inbox(
    user: CanRead,
    events: Events,
    last_event_id: Annotated[
        str | None,
        Header(pattern=r"^\d+-\d+$", description="The last event id seen, on a reconnect"),
    ] = None,
) -> AsyncIterator[ServerSentEvent]:
    """The inbox's live updates (Step 7.2): a `conversation` event (`conversation_id`,
    `change`, `status`) whenever one of the tenant's conversations changes, for the inbox
    to fetch its list again. A new connection gets only what happens from now on; a
    reconnect with `Last-Event-ID` also gets what it missed."""
    key = inbox_key_for(user.tenant_id)
    yield ServerSentEvent(retry=RETRY_MS)
    after = last_event_id or await events.last_id(key)
    while True:
        for entry_id, event in await events.read(key, after):
            yield ServerSentEvent(id=entry_id, event=event.type, data=event)
            after = entry_id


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
            selectinload(Conversation.assigned_user),
            selectinload(Conversation.messages).selectinload(Message.author),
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


RETRY_MS = 3000  # tells the browser to reconnect 3 s after the connection drops


async def conversation_stream(conversation_id: uuid.UUID, _: CanRead, db: TenantDb) -> str:
    """The conversation's event stream key, once it is known to be this tenant's (404
    otherwise, before any stream starts). The session is released straight away: the
    stream can stay open for hours, and must not hold a database connection meanwhile."""
    tenant_id = await db.scalar(
        select(Conversation.tenant_id).where(Conversation.id == conversation_id)
    )
    if tenant_id is None:
        raise NotFound("conversation_not_found", f"No conversation {conversation_id}")
    await db.close()
    return stream_key_for(tenant_id, conversation_id)


@router.get(
    "/{conversation_id}/events",
    response_class=EventSourceResponse,
    responses={401: {"description": "Not logged in"}, 404: {"description": "No such conversation"}},
)
async def stream_events(
    key: Annotated[str, Depends(conversation_stream)],
    events: Events,
    last_event_id: Annotated[
        str | None,
        Header(
            pattern=r"^\d+-\d+$",
            description="Sent by the browser when it reconnects: the last event id it saw",
        ),
    ] = None,
) -> AsyncIterator[ServerSentEvent]:
    """The conversation's live updates as Server-Sent Events (Step 5.3), until the client
    disconnects. `event` is `run`, `step` or `reply`; `data` is the event as JSON; `id` is
    its Redis stream id.

    - New connection: every event still kept (about a day), then live ones.
    - Reconnect with `Last-Event-ID`: only the events after that id, so none are missed
      or repeated.
    - A `: ping` comment every 15 s while nothing happens keeps proxies from closing it.
    """
    yield ServerSentEvent(retry=RETRY_MS)
    after = last_event_id or "0"
    while True:
        for entry_id, event in await events.read(key, after):
            yield ServerSentEvent(id=entry_id, event=event.type, data=event)
            after = entry_id


# --- The trace (Step 7.2, D-042) -----------------------------------------------------------


class SpanOut(BaseModel):
    """One span of a run's trace: the run, a layer, a model call or a tool call. The
    dashboard builds the tree from `parent_id` and `position`."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    parent_id: uuid.UUID | None
    position: int
    kind: str
    name: str
    agent: str
    started_at: datetime | None
    seconds: float
    model: str | None
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    cost_micro_usd: int
    details: dict[str, Any]


class RunTrace(AgentRunOut):
    """A run with its cost and its spans (empty for runs from before Step 7.2)."""

    cost_micro_usd: int
    resumes: int
    # Finished after a staff member took over: the answer it didn't send (Step 7.3).
    unsent_reply: str | None
    spans: list[SpanOut]


@router.get(
    "/{conversation_id}/trace",
    responses={401: {"description": "Not logged in"}, 404: {"description": "No such conversation"}},
)
async def get_trace(conversation_id: uuid.UUID, _: CanRead, db: TenantDb) -> list[RunTrace]:
    """Every agent run of the conversation, oldest first, each with its spans."""
    conversation = await db.scalar(
        select(Conversation)
        .where(Conversation.id == conversation_id)
        .options(selectinload(Conversation.agent_runs))
    )
    if conversation is None:
        raise NotFound("conversation_not_found", f"No conversation {conversation_id}")
    run_ids = [run.id for run in conversation.agent_runs]
    spans: dict[uuid.UUID, list[SpanOut]] = {run_id: [] for run_id in run_ids}
    if run_ids:
        rows = await db.scalars(
            select(TraceSpan)
            .where(TraceSpan.agent_run_id.in_(run_ids))
            .order_by(TraceSpan.agent_run_id, TraceSpan.position)
        )
        for row in rows:
            spans[row.agent_run_id].append(SpanOut.model_validate(row))
    return [
        RunTrace(
            **AgentRunOut.model_validate(run).model_dump(),
            cost_micro_usd=run.cost_micro_usd,
            resumes=run.resumes,
            unsent_reply=run.unsent_reply,
            spans=spans[run.id],
        )
        for run in conversation.agent_runs
    ]

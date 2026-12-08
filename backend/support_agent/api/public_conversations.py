"""A customer reads their own conversation and follows it live (Step 7.1).

    GET /public/{tenant_slug}/conversations/{id}          the messages so far
    GET /public/{tenant_slug}/conversations/{id}/events   live updates (SSE)

Both need the customer token, as posting does (D-040), and a conversation that isn't this
customer's is 404, the same as one that doesn't exist.

Customers see less than staff (D-041). No flags, no staff ids, and no agent or node
names: a `step` event becomes a `progress` event with a sentence a customer understands
("Checking your payments…"), and `flag` events are left out. Staff replies and system
lines ("Asha from support joined the chat") come as `message` events with only the staff
member's first name (Step 7.3); the customer's own messages are already on their screen. The ids are still the
Redis stream ids, so a reconnect with `Last-Event-ID` works as it does for staff.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from support_agent.api.deps import Events, get_session_factory
from support_agent.api.errors import NotFound
from support_agent.api.messages import customer_bearer, find_tenant, verify_customer
from support_agent.db.models import (
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageSender,
)
from support_agent.db.session import tenant_session
from support_agent.events import (
    Event,
    MessageEvent,
    ReplyEvent,
    RunEvent,
    StepEvent,
    now,
    stream_key_for,
)

router = APIRouter(prefix="/public/{tenant_slug}/conversations", tags=["public"])

RETRY_MS = 3000  # the browser reconnects 3 s after the connection drops

RESPONSES: dict[int | str, dict[str, object]] = {
    401: {"description": "No customer token, or an invalid or expired one"},
    404: {"description": "No such store, or no such conversation for this customer"},
}


class PublicMessage(BaseModel):
    id: uuid.UUID
    sender: MessageSender
    content: str
    author: str | None  # a staff reply's writer, first name only (Step 7.3)
    created_at: datetime

    @classmethod
    def of(cls, message: Message) -> "PublicMessage":
        author = message.author.name.split()[0] if message.author and message.author.name else None
        return cls(
            id=message.id,
            sender=message.sender,
            content=message.content,
            author=author,
            created_at=message.created_at,
        )


class PublicConversation(BaseModel):
    id: uuid.UUID
    status: ConversationStatus
    messages: list[PublicMessage]


class ProgressEvent(BaseModel):
    """What the agents are doing, in words for the customer."""

    type: Literal["progress"] = "progress"
    run_id: uuid.UUID
    text: str
    at: datetime = Field(default_factory=now)


# Which step means what, for the customer. Keyed by (agent, node) as the worker publishes
# them; steps not listed (plans, a worker's model turn, LangGraph's own) say nothing new.
PROGRESS: dict[tuple[str, str], str] = {
    ("main", "triage"): "Reading your message…",
    ("orders", "manager"): "Our orders team is on it…",
    ("billing", "manager"): "Our billing team is on it…",
    ("orders/tracking", "tools"): "Checking your order and delivery…",
    ("orders/cancellations", "tools"): "Looking into the cancellation…",
    ("billing/payments", "tools"): "Checking your payments…",
    ("billing/refund_desk", "tools"): "Looking into the refund…",
    ("main", "merge"): "Writing a reply…",
    ("main", "supervisor"): "Double-checking the answer…",
}


def for_customer(event: Event) -> RunEvent | ReplyEvent | ProgressEvent | MessageEvent | None:
    """The event as the customer may see it, or None to leave it out."""
    if isinstance(event, StepEvent):
        text = PROGRESS.get((event.agent, event.node))
        return ProgressEvent(run_id=event.run_id, text=text, at=event.at) if text else None
    if isinstance(event, RunEvent | ReplyEvent):
        return event
    if isinstance(event, MessageEvent) and event.sender != "customer":
        return event  # a staff reply or a system line; their own are on screen already
    return None  # flags are for staff only


async def own_conversation(
    factory: async_sessionmaker[AsyncSession],
    tenant_slug: str,
    conversation_id: uuid.UUID,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    with_messages: bool = False,
) -> Conversation:
    """The conversation, if it is the token's customer's, at the token's shop."""
    tenant = await find_tenant(factory, tenant_slug)
    claims = verify_customer(tenant, credentials)
    query = (
        select(Conversation)
        .join(Customer)
        .where(Conversation.id == conversation_id, Customer.email == claims.email)
    )
    if with_messages:
        query = query.options(selectinload(Conversation.messages).selectinload(Message.author))
    async with tenant_session(tenant.id, factory=factory) as session:
        conversation = await session.scalar(query)
    # Someone else's conversation looks exactly like one that doesn't exist.
    if conversation is None:
        raise NotFound("conversation_not_found", f"No conversation {conversation_id}")
    return conversation


Factory = Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)]
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(customer_bearer)]


@router.get("/{conversation_id}", responses=RESPONSES)
async def get_conversation(
    tenant_slug: str, conversation_id: uuid.UUID, factory: Factory, credentials: Credentials
) -> PublicConversation:
    """The conversation and its messages, oldest first: what the chat shows on reload."""
    conversation = await own_conversation(
        factory, tenant_slug, conversation_id, credentials, with_messages=True
    )
    return PublicConversation(
        id=conversation.id,
        status=conversation.status,
        messages=[PublicMessage.of(m) for m in conversation.messages],
    )


async def customer_stream(
    tenant_slug: str, conversation_id: uuid.UUID, factory: Factory, credentials: Credentials
) -> str:
    """The stream key, checked before the stream starts (401 or 404 as a plain response).
    No database session stays open while the stream does."""
    conversation = await own_conversation(factory, tenant_slug, conversation_id, credentials)
    return stream_key_for(conversation.tenant_id, conversation.id)


@router.get("/{conversation_id}/events", response_class=EventSourceResponse, responses=RESPONSES)
async def stream_customer_events(
    key: Annotated[str, Depends(customer_stream)],
    events: Events,
    last_event_id: Annotated[
        str | None,
        Header(pattern=r"^\d+-\d+$", description="The last event id seen, on a reconnect"),
    ] = None,
) -> AsyncIterator[ServerSentEvent]:
    """Live updates for the customer: `run` (status), `progress` (a sentence), `reply`,
    and `message` (a staff reply or a system line, Step 7.3).
    Replays what is still kept, then streams; pings every 15 s while idle."""
    yield ServerSentEvent(retry=RETRY_MS)
    after = last_event_id or "0"
    said: set[tuple[uuid.UUID, str]] = set()  # (run, sentence): each said once per run
    while True:
        for entry_id, event in await events.read(key, after):
            after = entry_id
            shown = for_customer(event)
            if shown is None:
                continue
            if isinstance(shown, ProgressEvent):
                # A second tool call, or the manager finishing again, says nothing new.
                if (shown.run_id, shown.text) in said:
                    continue
                said.add((shown.run_id, shown.text))
            yield ServerSentEvent(id=entry_id, event=shown.type, data=shown)

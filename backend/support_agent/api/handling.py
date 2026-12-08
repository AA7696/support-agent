"""Staff take a conversation from the AI and give it back (Step 7.3, D-043).

    POST /conversations/{id}/take-over   claim it: the AI stops answering
    POST /conversations/{id}/messages    the owner replies to the customer
    POST /conversations/{id}/hand-back   the AI answers again (and any unanswered message)
    POST /conversations/{id}/resolve     close it

Exactly one party answers a conversation at a time:

    ai_handling ──take over──▶ human_handling, assigned to you ──hand back──▶ ai_handling
    human_handling, nobody assigned (the agents handed over) ──take over──▶ assigned to you

Two staff members can click at the same moment, so each route locks the conversation's
row (SELECT ... FOR UPDATE), reads it again and only then decides: the second request
waits for the first and then sees its result, 409 `conversation_taken`. The worker locks
the same row before it posts a reply, so a run that finishes after a takeover keeps its
answer instead of sending it (worker/jobs.py).

Every change posts a message the customer sees ("Asha from support joined the chat") and
publishes a `message` event, which reaches the customer's chat, the staff conversation
page and the inbox.
"""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from support_agent.api.conversations import CanHandle, MessageOut, StaffRef
from support_agent.api.deps import InboxPublisher, TenantDb, get_queue
from support_agent.api.errors import Conflict, NotFound, ServiceUnavailable
from support_agent.db.models import (
    AgentRun,
    AgentRunStatus,
    Conversation,
    ConversationStatus,
    Message,
    MessageSender,
    User,
)
from support_agent.events import MessageEvent
from support_agent.queue import Job, JobQueue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/conversations", tags=["handling"])

RESPONSES: dict[int | str, dict[str, object]] = {
    401: {"description": "Not logged in"},
    403: {"description": "Your role can't act on conversations"},
    404: {"description": "No such conversation"},
    409: {"description": "Someone else holds it, or its state doesn't allow this"},
}

# A run of the conversation that is still going: handing back must not start another.
UNFINISHED = (AgentRunStatus.QUEUED, AgentRunStatus.RUNNING, AgentRunStatus.WAITING_APPROVAL)


def first_name(user: User) -> str:
    """The most of a staff member's name a customer sees."""
    return user.name.split()[0] if user.name.strip() else "A colleague"


def joined(user: User) -> str:
    return f"{first_name(user)} from support joined the chat."


HANDED_BACK = "You're back with our AI assistant. Ask away."
RESOLVED = "This conversation was marked as resolved. Write again any time."


class StaffReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=4000)


class Handled(BaseModel):
    """The conversation after the change, and the message it posted."""

    id: uuid.UUID
    status: ConversationStatus
    assigned_user: StaffRef | None
    message: MessageOut | None  # None when nothing changed (taking over twice)
    # Hand back only: an agent run was queued for the customer's unanswered message.
    agent_run_id: uuid.UUID | None = None


async def locked(db: AsyncSession, conversation_id: uuid.UUID) -> Conversation:
    """The conversation, locked until the commit, and read fresh: whatever another
    request changed before we got the lock is what we decide on."""
    conversation = await db.scalar(
        select(Conversation).where(Conversation.id == conversation_id).with_for_update()
    )
    if conversation is None:
        raise NotFound("conversation_not_found", f"No conversation {conversation_id}")
    return conversation


async def owner_name(db: AsyncSession, conversation: Conversation) -> str:
    owner = await db.get(User, conversation.assigned_user_id)
    return owner.name if owner else "Someone else"


async def refuse_unless_free(db: AsyncSession, conversation: Conversation, user: User) -> None:
    """409 if the conversation belongs to another staff member."""
    if conversation.assigned_user_id not in (None, user.id):
        name = await owner_name(db, conversation)
        raise Conflict("conversation_taken", f"{name} is handling this conversation")


def refuse_while_waiting(conversation: Conversation) -> None:
    if conversation.status == ConversationStatus.NEEDS_APPROVAL:
        raise Conflict(
            "approval_pending",
            "An action is waiting for approval: decide it first, so no paused run is left",
        )


def refuse_if_resolved(conversation: Conversation) -> None:
    if conversation.status == ConversationStatus.RESOLVED:
        raise Conflict("conversation_resolved", "This conversation is resolved")


def post(
    db: AsyncSession, conversation: Conversation, sender: MessageSender, content: str, user: User
) -> Message:
    message = Message(
        conversation_id=conversation.id,
        sender=sender,
        content=content,
        author_user_id=user.id if sender == MessageSender.STAFF else None,
    )
    db.add(message)
    conversation.last_message_at = func.now()
    return message


async def done(
    db: AsyncSession,
    conversation: Conversation,
    message: Message | None,
    user: User,
    events: InboxPublisher,
    agent_run_id: uuid.UUID | None = None,
) -> Handled:
    """Commit, announce the message, and say what the conversation looks like now."""
    await db.commit()
    await db.refresh(conversation)
    message_out = None
    if message is not None:
        await db.refresh(message)
        message_out = MessageOut.model_validate(message).model_copy(
            update={"author": StaffRef.model_validate(user) if message.author_user_id else None}
        )
        if events is not None:
            await events.publish(
                conversation.tenant_id,
                conversation.id,
                MessageEvent(
                    message_id=message.id,
                    sender="staff" if message.sender == MessageSender.STAFF else "system",
                    content=message.content,
                    author=first_name(user) if message.author_user_id else None,
                    status=conversation.status.value,
                ),
            )
    owner = (
        await db.get(User, conversation.assigned_user_id) if conversation.assigned_user_id else None
    )
    return Handled(
        id=conversation.id,
        status=conversation.status,
        assigned_user=StaffRef.model_validate(owner) if owner else None,
        message=message_out,
        agent_run_id=agent_run_id,
    )


@router.post("/{conversation_id}/take-over", responses=RESPONSES)
async def take_over(
    conversation_id: uuid.UUID, user: CanHandle, db: TenantDb, events: InboxPublisher
) -> Handled:
    """Claim the conversation: from now on you answer it and the agents stay out. A run
    already working finishes, but its reply isn't sent. Taking over one you already hold
    changes nothing."""
    conversation = await locked(db, conversation_id)
    refuse_if_resolved(conversation)
    refuse_while_waiting(conversation)
    await refuse_unless_free(db, conversation, user)
    if conversation.assigned_user_id == user.id:
        return await done(db, conversation, None, user, events)
    conversation.status = ConversationStatus.HUMAN_HANDLING
    conversation.assigned_user_id = user.id
    message = post(db, conversation, MessageSender.SYSTEM, joined(user), user)
    return await done(db, conversation, message, user, events)


@router.post("/{conversation_id}/messages", responses=RESPONSES)
async def reply(
    conversation_id: uuid.UUID,
    body: StaffReply,
    user: CanHandle,
    db: TenantDb,
    events: InboxPublisher,
) -> Handled:
    """Reply to the customer. Only the staff member who took the conversation over."""
    conversation = await locked(db, conversation_id)
    if conversation.assigned_user_id != user.id:
        if conversation.assigned_user_id is not None:
            await refuse_unless_free(db, conversation, user)
        raise Conflict("take_over_first", "Take the conversation over before replying")
    message = post(db, conversation, MessageSender.STAFF, body.content.strip(), user)
    return await done(db, conversation, message, user, events)


@router.post(
    "/{conversation_id}/hand-back",
    responses={**RESPONSES, 503: {"description": "Handed back, but the run couldn't be queued"}},
)
async def hand_back(
    conversation_id: uuid.UUID,
    user: CanHandle,
    db: TenantDb,
    events: InboxPublisher,
    queue: Annotated[JobQueue, Depends(get_queue)],
) -> Handled:
    """Give the conversation back to the AI: yours, or one nobody holds (the agents handed
    it over). If the customer's last message has no answer yet, a run is queued for it."""
    conversation = await locked(db, conversation_id)
    refuse_if_resolved(conversation)
    refuse_while_waiting(conversation)
    await refuse_unless_free(db, conversation, user)
    if conversation.status != ConversationStatus.HUMAN_HANDLING:
        raise Conflict("not_with_a_person", "The AI is already handling this conversation")
    unanswered = await unanswered_message(db, conversation.id)
    conversation.status = ConversationStatus.AI_HANDLING
    conversation.assigned_user_id = None
    message = post(db, conversation, MessageSender.SYSTEM, HANDED_BACK, user)
    run = None
    if unanswered is not None and not await has_unfinished_run(db, conversation.id):
        run = AgentRun(conversation_id=conversation.id, trigger_message_id=unanswered)
        db.add(run)
        await db.flush()  # its id, for the answer and the job
    handled = await done(db, conversation, message, user, events, run.id if run else None)
    if run is None:
        return handled
    try:
        await queue.send(Job(run.id, user.tenant_id))
    except Exception as exc:
        # As for a new message: nothing is left queued that no job will pick up. The
        # conversation goes back to waiting for a person.
        logger.exception("Couldn't queue agent run %s", run.id)
        run.status = AgentRunStatus.FAILED
        run.error = f"Couldn't queue the run: {type(exc).__name__}"
        conversation.status = ConversationStatus.HUMAN_HANDLING
        await db.commit()
        raise ServiceUnavailable(
            "queue_unavailable", "Handed back, but the AI couldn't be asked to answer"
        ) from exc
    return handled


@router.post("/{conversation_id}/resolve", responses=RESPONSES)
async def resolve(
    conversation_id: uuid.UUID, user: CanHandle, db: TenantDb, events: InboxPublisher
) -> Handled:
    """Close the conversation. If the customer writes again, it reopens with the AI."""
    conversation = await locked(db, conversation_id)
    refuse_if_resolved(conversation)
    refuse_while_waiting(conversation)
    await refuse_unless_free(db, conversation, user)
    conversation.status = ConversationStatus.RESOLVED
    conversation.assigned_user_id = None
    message = post(db, conversation, MessageSender.SYSTEM, RESOLVED, user)
    return await done(db, conversation, message, user, events)


async def unanswered_message(db: AsyncSession, conversation_id: uuid.UUID) -> uuid.UUID | None:
    """The customer's latest message, if nothing from the AI or staff came after it."""
    latest = await db.scalar(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .where(Message.sender != MessageSender.SYSTEM)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
    )
    return latest.id if latest is not None and latest.sender == MessageSender.CUSTOMER else None


async def has_unfinished_run(db: AsyncSession, conversation_id: uuid.UUID) -> bool:
    found = await db.scalar(
        select(AgentRun.id)
        .where(AgentRun.conversation_id == conversation_id, AgentRun.status.in_(UNFINISHED))
        .limit(1)
    )
    return found is not None

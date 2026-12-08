"""A customer posts a message (Step 5.1): saved, queued for the agents, answered later.

    POST /public/{tenant_slug}/messages  →  202 Accepted, in milliseconds

The route saves the customer's message and a queued agent run, commits, and only then
sends the job: a worker that received it any earlier could look for a run that isn't in
the database yet. If the send fails, the run is marked failed and the customer gets a 503
to retry; nothing is left queued that no job will ever pick up.

Who is writing (Step 6.3, D-040): the request carries a customer token signed by the
shop's own site (auth/customer_tokens.py), checked against the tenant's secret before
anything is saved. The customer's email comes from the token, never from the body, so
nobody can write as someone else; the policy engine later refuses every order that isn't
this customer's. No token, a bad one, or one for another shop: 401.
"""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support_agent.agents.store_client import SecretNotFound, resolve_secret
from support_agent.api.deps import InboxPublisher, get_queue, get_session_factory
from support_agent.api.errors import NotAuthenticated, NotFound, ServiceUnavailable
from support_agent.auth.customer_tokens import CustomerClaims, decode_customer_token
from support_agent.auth.tokens import InvalidToken
from support_agent.db.models import (
    AgentRun,
    AgentRunStatus,
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageSender,
    Tenant,
)
from support_agent.db.session import all_tenants_session, tenant_session
from support_agent.events import MessageEvent
from support_agent.queue import Job, JobQueue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/public/{tenant_slug}", tags=["public"])

# While a person handles the conversation (or must approve something), the agents stay out.
AGENTS_STAY_OUT = {ConversationStatus.HUMAN_HANDLING, ConversationStatus.NEEDS_APPROVAL}


class PostMessage(BaseModel):
    # Who is writing comes from the customer token, not from here.
    # Leave out to start a new conversation; give it to continue one.
    conversation_id: uuid.UUID | None = None
    content: str = Field(min_length=1, max_length=4000)


class MessageAccepted(BaseModel):
    conversation_id: uuid.UUID
    message_id: uuid.UUID
    # None when a person is handling the conversation: no agent run was queued.
    agent_run_id: uuid.UUID | None


async def find_tenant(factory: async_sessionmaker[AsyncSession], slug: str) -> Tenant:
    # Every tenant, by name: the tenant isn't known until the slug is looked up.
    async with all_tenants_session(factory=factory) as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == slug))
    if tenant is None:
        raise NotFound("tenant_not_found", f"No store {slug!r}")
    return tenant


# The customer token, as "Authorization: Bearer <token>". auto_error=False: our own 401.
customer_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="CustomerToken",
    description="A customer token signed by the shop's site (support-customer-token locally)",
)


def verify_customer(
    tenant: Tenant, credentials: HTTPAuthorizationCredentials | None
) -> CustomerClaims:
    """The customer the token names, checked against this tenant's own secret."""
    if credentials is None:
        raise NotAuthenticated("customer_token_required", "Send the customer token")
    try:
        secret = resolve_secret(tenant.customer_token_secret_ref)
    except SecretNotFound as exc:  # our configuration, not the customer's fault
        logger.error("Tenant %s has no customer-token secret: %s", tenant.slug, exc)
        raise ServiceUnavailable(
            "customer_tokens_unavailable", "Messages can't be accepted right now"
        ) from exc
    try:
        return decode_customer_token(
            credentials.credentials, secret=secret, tenant_slug=tenant.slug
        )
    except InvalidToken:
        # One answer for every failure (expired, tampered, another shop): details help attackers.
        raise NotAuthenticated(
            "invalid_customer_token", "The customer token is invalid or has expired"
        ) from None


async def find_or_create_customer(session: AsyncSession, claims: CustomerClaims) -> Customer:
    customer = await session.scalar(select(Customer).where(Customer.email == claims.email))
    if customer is None:
        customer = Customer(email=claims.email, name=claims.name)
        session.add(customer)
    return customer


async def find_or_start_conversation(
    session: AsyncSession, body: PostMessage, customer: Customer
) -> Conversation:
    if body.conversation_id is None:
        new = Conversation(customer=customer, subject=body.content[:200])
        session.add(new)
        return new
    conversation = await session.scalar(
        select(Conversation).where(Conversation.id == body.conversation_id)
    )
    # Someone else's conversation looks exactly like one that doesn't exist.
    if conversation is None or conversation.customer_id != customer.id:
        raise NotFound("conversation_not_found", f"No conversation {body.conversation_id}")
    if conversation.status == ConversationStatus.RESOLVED:
        conversation.status = ConversationStatus.AI_HANDLING  # the customer wrote again
    return conversation


@router.post(
    "/messages",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        401: {"description": "No customer token, or an invalid or expired one"},
        404: {"description": "No such store, or no such conversation for this customer"},
        503: {"description": "The job queue is unavailable; try again"},
    },
)
async def post_message(
    tenant_slug: str,
    body: PostMessage,
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    queue: Annotated[JobQueue, Depends(get_queue)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(customer_bearer)],
    inbox: InboxPublisher,
) -> MessageAccepted:
    """Save the message and queue an agent run for it. The reply arrives later."""
    tenant = await find_tenant(factory, tenant_slug)
    claims = verify_customer(tenant, credentials)  # before anything is saved
    async with tenant_session(tenant.id, factory=factory) as session:
        customer = await find_or_create_customer(session, claims)
        conversation = await find_or_start_conversation(session, body, customer)
        message = Message(
            conversation=conversation, sender=MessageSender.CUSTOMER, content=body.content
        )
        conversation.last_message_at = func.now()
        session.add(message)
        await session.flush()  # ids for the run below
        run = None
        if conversation.status not in AGENTS_STAY_OUT:
            run = AgentRun(conversation_id=conversation.id, trigger_message_id=message.id)
            session.add(run)
        await session.commit()  # before the send: the worker must find the run

        accepted = MessageAccepted(
            conversation_id=conversation.id,
            message_id=message.id,
            agent_run_id=run.id if run else None,
        )
        if inbox is not None:  # staff see the new message at once (Steps 7.2 and 7.3)
            await inbox.publish(
                tenant.id,
                conversation.id,
                MessageEvent(
                    message_id=message.id,
                    sender="customer",
                    content=message.content,
                    status=conversation.status.value,
                ),
            )
        if run is None:
            return accepted
        try:
            await queue.send(Job(run.id, tenant.id))
        except Exception as exc:
            logger.exception("Couldn't queue agent run %s", run.id)
            run.status = AgentRunStatus.FAILED
            run.error = f"Couldn't queue the run: {type(exc).__name__}"
            await session.commit()
            raise ServiceUnavailable(
                "queue_unavailable", "Your message was saved, but couldn't be answered now"
            ) from exc
    return accepted

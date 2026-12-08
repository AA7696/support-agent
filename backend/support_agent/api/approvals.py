"""Actions waiting for a person (Step 6.2): list them, and decide.

    GET  /approvals                  the tenant's pending approvals, oldest first
    POST /approvals/{id}/decision    approve, edit (a lower refund amount) or reject

Deciding records who decided, when, what and why in the approval's row, the audit trail
of human decisions. Once the run's last pending approval is decided, the run is queued
again and a job sent: the worker resumes the run from its pause (D-039, O-3). The api
never runs agents or touches the store itself.

Like every route here, nothing mentions tenant_id: the session is the token's tenant's,
so another tenant's approval doesn't exist for this request (404, never 403).
"""

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select

from support_agent.api.conversations import CanHandle, CanRead, CustomerOut
from support_agent.api.deps import InboxPublisher, TenantDb, get_queue
from support_agent.api.errors import Conflict, NotFound, ServiceUnavailable, Unprocessable
from support_agent.approvals import edited_refund
from support_agent.db.models import (
    AgentRun,
    AgentRunStatus,
    Approval,
    ApprovalStatus,
    Conversation,
    ConversationStatus,
    Customer,
)
from support_agent.events import InboxEvent
from support_agent.policy import REFUND_TOOL
from support_agent.queue import Job, JobQueue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/approvals", tags=["approvals"])


class ApprovalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID
    agent_run_id: uuid.UUID
    agent_name: str
    tool_name: str
    subject: str
    arguments: dict[str, Any]
    policy_rule: str
    policy_reason: str
    status: ApprovalStatus
    edited_arguments: dict[str, Any] | None
    decided_by_user_id: uuid.UUID | None
    decided_at: datetime | None
    note: str | None
    created_at: datetime
    # Whose conversation, for the queue (Step 7.3). Filled in by the list only.
    customer: CustomerOut | None = None


class Decision(BaseModel):
    """What the person decided. `note` may be shown to the customer: on a rejection the
    agent explains it in its reply."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["approve", "edit", "reject"]
    # Only for "edit", only for refunds, and only lower than what was asked.
    amount_rupees: Annotated[Decimal, Field(gt=0, max_digits=10, decimal_places=2)] | None = None
    note: Annotated[str, Field(max_length=500)] = ""

    @model_validator(mode="after")
    def fits_the_action(self) -> "Decision":
        if self.action == "edit" and self.amount_rupees is None:
            raise ValueError("an edit needs amount_rupees")
        if self.action != "edit" and self.amount_rupees is not None:
            raise ValueError("amount_rupees is only for an edit")
        if self.action == "reject" and not self.note.strip():
            raise ValueError("a rejection needs a note: the customer is told why")
        return self


class Decided(ApprovalOut):
    # True: this was the run's last pending approval, so the run was sent to resume.
    resumed: bool


@router.get("", responses={401: {"description": "Not logged in"}})
async def list_approvals(
    _: CanRead,
    db: TenantDb,
    status: ApprovalStatus = ApprovalStatus.PENDING,
    conversation_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[ApprovalOut]:
    """Oldest first: the one that has waited longest is the next to decide. Each with
    its customer, for the queue (Step 7.3); `conversation_id` limits it to one
    conversation, for that conversation's page."""
    query = (
        select(Approval, Customer)
        .join(Conversation, Conversation.id == Approval.conversation_id)
        .join(Customer, Customer.id == Conversation.customer_id)
        .where(Approval.status == status)
    )
    if conversation_id is not None:
        query = query.where(Approval.conversation_id == conversation_id)
    rows = await db.execute(query.order_by(Approval.created_at, Approval.id).limit(limit))
    return [
        ApprovalOut.model_validate(approval).model_copy(
            update={"customer": CustomerOut.model_validate(customer)}
        )
        for approval, customer in rows
    ]


@router.post(
    "/{approval_id}/decision",
    responses={
        401: {"description": "Not logged in"},
        403: {"description": "Your role can't approve actions"},
        404: {"description": "No such approval"},
        409: {"description": "Already decided"},
        422: {"description": "The decision doesn't fit this approval"},
        503: {"description": "Decided, but the run couldn't be resumed; a person takes it"},
    },
)
async def decide(
    approval_id: uuid.UUID,
    body: Decision,
    user: CanHandle,
    db: TenantDb,
    queue: Annotated[JobQueue, Depends(get_queue)],
    inbox: InboxPublisher,
) -> Decided:
    approval = await db.scalar(select(Approval).where(Approval.id == approval_id))
    if approval is None:
        raise NotFound("approval_not_found", f"No approval {approval_id}")
    # One decision at a time per run: lock the run first. Two people deciding the run's
    # last two approvals at once would otherwise each see the other still pending, and
    # neither would resume the run.
    run = await db.scalar(
        select(AgentRun).where(AgentRun.id == approval.agent_run_id).with_for_update()
    )
    assert run is not None  # the foreign key
    await db.refresh(approval, with_for_update=True)  # read again, now that we hold the lock
    if approval.status != ApprovalStatus.PENDING:
        raise Conflict("approval_decided", "Someone has already decided this")

    approval.status, approval.edited_arguments = _apply(approval, body)
    approval.decided_by_user_id = user.id
    approval.decided_at = func.now()
    approval.note = body.note.strip() or None
    await db.flush()

    pending = await db.scalar(
        select(func.count())
        .select_from(Approval)
        .where(Approval.agent_run_id == run.id, Approval.status == ApprovalStatus.PENDING)
    )
    resume = pending == 0 and run.status == AgentRunStatus.WAITING_APPROVAL
    conversation = await db.get_one(Conversation, run.conversation_id)
    if resume:
        run.status = AgentRunStatus.QUEUED
        if conversation.status == ConversationStatus.NEEDS_APPROVAL:
            conversation.status = ConversationStatus.AI_HANDLING
    await db.commit()  # before the send: the worker must find the decision and the run
    await db.refresh(approval)
    if inbox is not None:  # the inbox's "needs approval" list changes (Step 7.2)
        await inbox.publish_inbox(
            user.tenant_id, InboxEvent(conversation_id=conversation.id, change="decision")
        )

    if resume:
        try:
            await queue.send(Job(run.id, user.tenant_id))
        except Exception as exc:
            # As for a new message: nothing is left queued that no job will pick up. The
            # decision stands; the conversation goes to a person.
            logger.exception("Couldn't queue the resume of run %s", run.id)
            run.status = AgentRunStatus.FAILED
            run.error = f"Couldn't queue the resume: {type(exc).__name__}"
            conversation.status = ConversationStatus.HUMAN_HANDLING
            await db.commit()
            raise ServiceUnavailable(
                "queue_unavailable", "The decision was saved, but the run couldn't be resumed"
            ) from exc
    return Decided(**ApprovalOut.model_validate(approval).model_dump(), resumed=resume)


def _apply(approval: Approval, body: Decision) -> tuple[ApprovalStatus, dict[str, Any] | None]:
    """The approval's new status and, for an edit, the arguments to run instead."""
    if body.action == "approve":
        return ApprovalStatus.APPROVED, None
    if body.action == "reject":
        return ApprovalStatus.REJECTED, None
    assert body.amount_rupees is not None  # the validator
    if approval.tool_name != REFUND_TOOL:
        raise Unprocessable("edit_not_allowed", "Only a refund's amount can be edited")
    asked = approval.arguments.get("amount_paise")
    if asked is not None and body.amount_rupees * 100 >= asked:
        raise Unprocessable("edit_not_lower", "An edit can only lower the refund")
    return ApprovalStatus.EDITED, edited_refund(approval.arguments, body.amount_rupees)

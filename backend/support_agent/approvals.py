"""Human approval (Step 6.2): a run pauses at an action that needs a person, and carries
on from that exact point once someone decides.

    run_tool ─ policy says needs_approval ─▶ approver.ask(request)
                 │ open the approval (a row in `approvals`, pending)
                 │ interrupt(payload) ── the run stops here; its state is in Postgres
                 ·
                 · a person approves, edits or rejects it (POST /approvals/{id}/decision)
                 · and the worker resumes the run with Command(resume={interrupt: decision})
                 ·
                 └ interrupt() returns the decision ─▶ run_tool runs the tool, runs it with
                   the edited arguments, or tells the model it was rejected and why

LangGraph re-runs an interrupted node from its start, so everything before interrupt()
runs again on resume. Opening the approval is therefore safe to repeat: it is unique per
run, tool and order, and a second open finds the first.

The same key gives decision 5 of the lesson: if the same action comes up again later in
the run (a supervisor retry asks Billing again), the earlier decision is reused instead
of asking a person twice. The store's idempotency key would stop a second refund anyway.

Without an approver (the CLI, the hand-written loop: no checkpointer, nowhere to pause)
nothing pauses: run_tool tells the model a colleague will review it, as in Step 6.1.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field

from support_agent.db.models import ApprovalStatus


@dataclass(frozen=True)
class ApprovalRequest:
    """An action the policy says needs a person, as run_tool saw it."""

    agent: str  # e.g. "billing.refund_desk"
    tool: str
    call_id: str  # the model's id for this tool call; the same on every re-run of the node
    arguments: dict[str, Any]  # the checked arguments, as JSON values
    rule: str  # the policy rule that asked for a person, e.g. "over_refund_limit"
    reason: str  # the policy's one sentence, shown to the person deciding

    @property
    def subject(self) -> str:
        """What the action is about. One approval per run, tool and subject."""
        return str(self.arguments.get("order_number", "")).upper()


Action = Literal["approve", "edit", "reject"]


class ApprovalDecision(BaseModel):
    """What a person decided. The resume value of the interrupt, as plain JSON."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Action
    # Only for "edit": the arguments to run the tool with instead.
    arguments: dict[str, Any] | None = None
    # Why. Required for a rejection: the model explains it to the customer.
    note: str = Field(default="", max_length=500)
    # Which approval this decides; filled in by the approver, for the audit trail.
    approval_id: uuid.UUID | None = None


@dataclass(frozen=True)
class OpenedApproval:
    """An approval as the database has it, after open()."""

    id: uuid.UUID
    status: ApprovalStatus
    call_id: str  # the tool call that first asked for it
    decision: ApprovalDecision | None  # set once someone decided


class ApprovalStore(Protocol):
    """Where approvals are kept: the worker's is the `approvals` table."""

    async def open(self, request: ApprovalRequest) -> OpenedApproval:
        """The approval for this request's run, tool and subject: the existing one, or a
        new pending one. Safe to call again with the same request."""
        ...


class Approver(Protocol):
    async def ask(self, request: ApprovalRequest) -> ApprovalDecision: ...


class PausingApprover:
    """Pauses the run until a person decides. Only works inside a graph run with a
    checkpointer: interrupt() needs somewhere to save the state."""

    def __init__(self, store: ApprovalStore):
        self.store = store

    async def ask(self, request: ApprovalRequest) -> ApprovalDecision:
        approval = await self.store.open(request)
        if approval.decision is not None and approval.call_id != request.call_id:
            # Decided already, for an earlier call in this run: don't ask twice.
            decision = approval.decision
        else:
            # First time here: the run stops. On resume: returns the person's decision.
            decision = ApprovalDecision.model_validate(
                interrupt(pause_payload(approval.id, request))
            )
        return decision.model_copy(update={"approval_id": approval.id})


def pause_payload(approval_id: uuid.UUID, request: ApprovalRequest) -> dict[str, Any]:
    """What the interrupt carries. The worker matches each interrupt to its approval by
    `approval_id`; the rest is for reading the paused state."""
    return {
        "approval_id": str(approval_id),
        "agent": request.agent,
        "tool": request.tool,
        "arguments": request.arguments,
        "rule": request.rule,
    }


def edited_refund(arguments: dict[str, Any], amount_rupees: Decimal) -> dict[str, Any]:
    """The refund's arguments with a new amount: the only edit allowed (decision 3). The
    computed `amount_paise` is dropped; the tool's own model works it out again."""
    edited = {k: v for k, v in arguments.items() if k != "amount_paise"}
    edited["amount_rupees"] = str(amount_rupees)
    return edited

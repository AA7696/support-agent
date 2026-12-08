"""The support backend's tables. Every table except `tenants` belongs to one tenant."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from support_agent.db.base import (
    Base,
    CreatedAt,
    TenantScoped,
    UUIDPrimaryKey,
    status_column,
)

# The version 1 tenant's customer-token secret reference (Step 6.3), and every new
# tenant's until it gets its own.
DEFAULT_CUSTOMER_SECRET_REF = "CUSTOMER_TOKEN_SECRET"

# --- Allowed values -------------------------------------------------------------


class UserRole(StrEnum):
    ADMIN = "admin"  # manages users and settings
    AGENT = "agent"  # handles conversations, approves actions
    VIEWER = "viewer"  # read-only


class ConversationStatus(StrEnum):
    AI_HANDLING = "ai_handling"
    NEEDS_APPROVAL = "needs_approval"  # a run is paused, waiting for a person (Phase 6)
    HUMAN_HANDLING = "human_handling"  # a staff member took over (Step 7.3)
    RESOLVED = "resolved"


class MessageSender(StrEnum):
    CUSTOMER = "customer"
    AI = "ai"
    STAFF = "staff"
    SYSTEM = "system"  # e.g. "A staff member joined the conversation"


class AgentRunStatus(StrEnum):
    QUEUED = "queued"  # on the SQS queue, not picked up yet
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"  # paused by the policy engine
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class ToolCallStatus(StrEnum):
    PROPOSED = "proposed"  # the model asked for it; not run yet
    EXECUTED = "executed"
    REJECTED = "rejected"  # denied by policy or by a person
    FAILED = "failed"  # ran, but the tool returned an error


class PolicyDecision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    NEEDS_APPROVAL = "needs_approval"


class ApprovalStatus(StrEnum):
    PENDING = "pending"  # the run is paused, waiting for a person
    APPROVED = "approved"  # run as the agent asked
    EDITED = "edited"  # run with the person's changes (a lower refund amount)
    REJECTED = "rejected"  # not run; the customer is told why


# --- Tables ---------------------------------------------------------------------


class Tenant(UUIDPrimaryKey, CreatedAt, Base):
    """A business using Support Agent. Not tenant-scoped itself."""

    __tablename__ = "tenants"

    slug: Mapped[str] = mapped_column(String(50), unique=True)  # e.g. "shop-a"
    name: Mapped[str] = mapped_column(String(200))
    # The tenant's store connection (D-018). The token itself is never stored here:
    # this is the *name* of the secret (an env var locally, an SSM parameter on AWS),
    # so a database dump or SQL injection can't reveal store credentials.
    store_api_url: Mapped[str] = mapped_column(String(300))
    store_api_token_ref: Mapped[str] = mapped_column(String(200))
    # Customers prove who they are with a token the store's own site signs (Step 6.3).
    # Like the store token, only a reference to the signing secret is stored (D-030).
    customer_token_secret_ref: Mapped[str] = mapped_column(
        String(200), default=DEFAULT_CUSTOMER_SECRET_REF, server_default=DEFAULT_CUSTOMER_SECRET_REF
    )


class User(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    """A staff member who logs in to the dashboard (logins in Step 2.3)."""

    __tablename__ = "users"

    # Unique across all tenants: at login the tenant isn't known yet, only the email.
    email: Mapped[str] = mapped_column(String(255), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[UserRole] = mapped_column(status_column(UserRole))
    password_hash: Mapped[str | None] = mapped_column(String(255))  # set in Step 2.3
    is_active: Mapped[bool] = mapped_column(default=True)


class Customer(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    """A shopper who chats with support. The same email may shop at two tenants."""

    __tablename__ = "customers"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_customers_tenant_email"),)

    email: Mapped[str] = mapped_column(String(255))
    name: Mapped[str | None] = mapped_column(String(120))

    conversations: Mapped[list["Conversation"]] = relationship(back_populates="customer")


class Conversation(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    __tablename__ = "conversations"
    __table_args__ = (
        # The inbox lists a tenant's conversations, most recent first.
        Index("ix_conversations_tenant_last_message", "tenant_id", "last_message_at"),
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id"), index=True)
    status: Mapped[ConversationStatus] = mapped_column(
        status_column(ConversationStatus), default=ConversationStatus.AI_HANDLING
    )
    # The staff member who took over, if any (Step 7.3).
    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    subject: Mapped[str | None] = mapped_column(String(200))
    last_message_at: Mapped[datetime] = mapped_column(server_default=func.now())

    customer: Mapped[Customer] = relationship(back_populates="conversations")
    assigned_user: Mapped["User | None"] = relationship()
    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation", order_by="Message.created_at"
    )
    agent_runs: Mapped[list["AgentRun"]] = relationship(
        back_populates="conversation", order_by="AgentRun.created_at"
    )


class Message(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    __tablename__ = "messages"
    __table_args__ = (
        # A staff message must say which staff member wrote it.
        CheckConstraint("sender <> 'staff' OR author_user_id IS NOT NULL", name="staff_has_author"),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    sender: Mapped[MessageSender] = mapped_column(status_column(MessageSender))
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    content: Mapped[str] = mapped_column(Text)
    # For an AI reply: the run that wrote it (Step 5.1). Unique, so a run can never post
    # two replies, even if two workers finish the same job. use_alter: agent_runs already
    # points at messages (trigger_message_id), so the two tables refer to each other.
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.id", use_alter=True), unique=True
    )
    # A customer message that looked like an attempt to manipulate the agents (Step 6.3):
    # why, and when it was flagged. For staff; it never decides anything by itself.
    flag_reason: Mapped[str | None] = mapped_column(Text)
    flagged_at: Mapped[datetime | None]

    conversation: Mapped[Conversation] = relationship(back_populates="messages")
    author: Mapped["User | None"] = relationship()


class AgentRun(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    """One run of the agent graph, answering one customer message (Phases 4-5)."""

    __tablename__ = "agent_runs"

    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    # The customer message that started this run.
    trigger_message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("messages.id"))
    status: Mapped[AgentRunStatus] = mapped_column(
        status_column(AgentRunStatus), default=AgentRunStatus.QUEUED
    )
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    # Totals for the trace view and cost limits. Cost in millionths of a US dollar,
    # an integer for the same reason money is paise in the store: no float rounding.
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cost_micro_usd: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)
    # Times the run continued from its last checkpoint instead of starting over (Step 5.2):
    # after a worker died mid-run, or after a failed attempt. A server default, so the
    # migration could add it to existing rows.
    resumes: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    # The answer of a run that finished after a staff member took over (Step 7.3): not
    # posted, as the person is answering now, but kept for them to read.
    unsent_reply: Mapped[str | None] = mapped_column(Text)

    conversation: Mapped[Conversation] = relationship(back_populates="agent_runs")
    tool_calls: Mapped[list["ToolCall"]] = relationship(
        back_populates="agent_run", order_by="ToolCall.created_at"
    )


class ToolCall(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    """A tool an agent asked to use, what the policy decided, and what happened."""

    __tablename__ = "tool_calls"

    agent_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    agent_name: Mapped[str] = mapped_column(String(80))  # e.g. "refund_worker"
    tool_name: Mapped[str] = mapped_column(String(80))  # e.g. "issue_refund"
    arguments: Mapped[dict[str, Any]]  # JSONB: what the model asked for
    result: Mapped[dict[str, Any] | None]  # JSONB: what the tool returned
    status: Mapped[ToolCallStatus] = mapped_column(
        status_column(ToolCallStatus), default=ToolCallStatus.PROPOSED
    )
    policy_decision: Mapped[PolicyDecision | None] = mapped_column(
        status_column(PolicyDecision)
    )  # filled in by the policy engine (Step 6.1)
    # Which rule decided, e.g. "over_refund_limit", and the version of the tenant's rules it
    # came from (Step 6.1): an audit can say why, by the rules of the day.
    policy_rule: Mapped[str | None] = mapped_column(String(60))
    policy_version: Mapped[int | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    error: Mapped[str | None] = mapped_column(Text)
    # For a call that waited for a person (Step 6.2): the approval that decided it.
    approval_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("approvals.id"))

    agent_run: Mapped[AgentRun] = relationship(back_populates="tool_calls")


class TraceSpan(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    """One piece of an agent run's work, for the trace view (Step 7.2, D-042): the run
    itself, a layer (a department, a worker), a model call or a tool call. Spans form a
    tree through `parent_id`; the worker rewrites a run's spans whenever it saves the run,
    from the whole result (a resumed run's included)."""

    __tablename__ = "trace_spans"

    agent_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trace_spans.id"))
    position: Mapped[int]  # order among its siblings
    kind: Mapped[str] = mapped_column(String(10))  # "run", "layer", "model" or "tool"
    name: Mapped[str] = mapped_column(String(120))  # e.g. "triage", "billing", "issue_refund"
    agent: Mapped[str] = mapped_column(String(80), default="")  # e.g. "billing.refund_desk"
    started_at: Mapped[datetime | None]  # None: not measured (fakes, failed calls)
    seconds: Mapped[float] = mapped_column(default=0.0)
    model: Mapped[str | None] = mapped_column(String(80))
    input_tokens: Mapped[int] = mapped_column(default=0)
    cached_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cost_micro_usd: Mapped[int] = mapped_column(default=0)  # priced when saved (D-042)
    details: Mapped[dict[str, Any]]  # JSONB: the form a model filled, a tool's arguments...


class Approval(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    """An action that waited for a person (Step 6.2), and what they decided: the audit
    record of every human decision, and the queue the dashboard lists (Step 7.3).

    Unique per run, tool and subject (the order number): LangGraph re-runs a paused node
    from its start on resume, and the second open must find the first row, not add one.
    It also means one decision covers the same action asked again later in the run."""

    __tablename__ = "approvals"
    __table_args__ = (UniqueConstraint("agent_run_id", "tool_name", "subject"),)

    agent_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"))
    agent_name: Mapped[str] = mapped_column(String(80))  # e.g. "billing.refund_desk"
    tool_name: Mapped[str] = mapped_column(String(80))
    subject: Mapped[str] = mapped_column(String(40))  # e.g. "ORD-10011"
    call_id: Mapped[str] = mapped_column(String(100))  # the model's tool call that asked
    arguments: Mapped[dict[str, Any]]  # JSONB: what the agent asked to do
    policy_rule: Mapped[str] = mapped_column(String(60))  # why a person is needed
    policy_reason: Mapped[str] = mapped_column(Text)
    status: Mapped[ApprovalStatus] = mapped_column(
        status_column(ApprovalStatus), default=ApprovalStatus.PENDING, index=True
    )
    # Filled in by the decision, all at once.
    edited_arguments: Mapped[dict[str, Any] | None]  # JSONB: what runs instead, if edited
    decided_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None]
    note: Mapped[str | None] = mapped_column(Text)  # the person's reason


class TenantPolicy(UUIDPrimaryKey, CreatedAt, TenantScoped, Base):
    """A tenant's policy rules (Step 6.1): which agent may use which tool, refund limits
    and windows, what always needs a person. One row per tenant. `rules` is JSON checked
    by policy.PolicyRules, so the engine's code stays the same for every tenant and the
    version 2 policy editor only edits this row."""

    __tablename__ = "policies"
    __table_args__ = (UniqueConstraint("tenant_id"),)

    # Raised by one on every change; each tool call records the version that decided it.
    version: Mapped[int] = mapped_column(default=1)
    rules: Mapped[dict[str, Any]]  # JSONB
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.clock_timestamp(), onupdate=func.clock_timestamp()
    )

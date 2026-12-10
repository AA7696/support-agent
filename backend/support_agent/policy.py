"""The policy engine (Step 6.1): every tool call is checked in code before it runs.

    model asks for a tool ─▶ run_tool ─▶ policy.decide(agent, tool, args)
                                            ├ allow           ─▶ the tool runs
                                            ├ deny            ─▶ not run; the model reads why
                                            └ needs_approval  ─▶ the run pauses until a
                                                                 person decides (Step 6.2,
                                                                 approvals.py)

Three ideas:
- **One choke point.** hand_loop.run_tool() is the only place a tool runs, for every
  engine and every agent, and it can't be called without a policy. A new tool is checked
  without anyone remembering to add a check.
- **Rules are data.** `PolicyRules` holds the numbers and lists (which agent may use
  which tool, the refund limit and window, what always needs a person), one row per
  tenant in the `policies` table. `check()` is the fixed engine that reads them.
- **Facts come from code, not from the model.** For money actions the policy asks the
  store itself what was paid and when the order was delivered. The model's arguments say
  only what it wants to do, never whether it is allowed to.

- **Whose order is it?** (Step 6.3) A run knows its customer from a verified token, set
  by the api before any model runs. For every tool on an order, the policy asks the store
  whose order it is; someone else's order is refused (`not_your_order`), and the model
  reads exactly what it would for an order that doesn't exist.

`check()` is pure (no I/O), so the rules are tested as a table of cases. `StorePolicy`
adds the I/O around it: it fetches the facts, fails closed when it can't, and hands each
outcome to a recorder (the worker writes it to `tool_calls`).
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from support_agent.agents.store_client import OrderNotFound, StoreClient
from support_agent.agents.store_tools import IST
from support_agent.approvals import ApprovalDecision, ApprovalRequest, Approver
from support_agent.db.models import PolicyDecision

logger = logging.getLogger(__name__)

ALLOW, DENY, NEEDS_APPROVAL = (
    PolicyDecision.ALLOW,
    PolicyDecision.DENY,
    PolicyDecision.NEEDS_APPROVAL,
)

# Tools that change something in the store. Every other tool only reads.
REFUND_TOOL = "issue_refund"
CANCEL_TOOL = "cancel_order"
ACTION_TOOLS = frozenset({REFUND_TOOL, CANCEL_TOOL})

# Rules whose refusal reads, to the model, exactly like an order that doesn't exist: a
# customer must not learn that someone else's order number is real.
LOOKS_NOT_FOUND = frozenset({"not_your_order", "order_not_found"})

# Order statuses (store-api's) after which an order can no longer be cancelled.
SHIPPED_STATUSES = frozenset({"shipped", "delivered"})


class PolicyRules(BaseModel):
    """One tenant's rules. Stored as JSON in `policies.rules`, checked by this model on the
    way in and out, so a typo in the database fails loudly instead of meaning "no rule"."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Agent label (e.g. "billing.refund_desk") -> the tools it may call. An agent that
    # isn't listed may call nothing.
    tools_by_agent: dict[str, list[str]] = Field(default_factory=dict)
    # Tools that always need a person, whatever the arguments.
    always_approve: list[str] = Field(default_factory=list)
    # Refunds up to this amount run without a person; above it, they need approval.
    refund_auto_limit_paise: int = Field(ge=0)
    # Refunds only within this many days of delivery.
    refund_window_days: int = Field(ge=0)
    # Step 8.2: a refund runs without a person only when the carrier recorded one of these
    # shipment statuses (store-api's). The store doesn't record returns or faults found
    # later, so "I don't want it" or "it broke" waits for a person who can check.
    instant_refund_reasons: list[str] = Field(default_factory=lambda: ["damaged", "lost"])


# What a new tenant starts with, and what the CLI uses (it runs without a database). The
# seed migration for demo-store wrote a copy of these values.
DEFAULT_RULES = PolicyRules(
    tools_by_agent={
        # The single agents of Steps 3.1-3.3 (support-agent-ask --engine loop|graph).
        "assistant": ["lookup_order", "track_shipment", "get_payments", "search_policy"],
        "orders.tracking": ["lookup_order", "track_shipment"],
        "orders.order_help": ["lookup_order", "search_policy"],
        "orders.cancellations": ["lookup_order", "cancel_order"],
        "billing.payments": ["lookup_order", "get_payments"],
        "billing.refunds": ["track_shipment", "search_policy"],
        "billing.refund_desk": ["get_payments", "issue_refund"],
    },
    always_approve=[],
    refund_auto_limit_paise=200_000,  # ₹2,000
    refund_window_days=30,
)

# Used when a tenant has no rules at all: nothing is allowed (fail closed).
NO_RULES = PolicyRules(refund_auto_limit_paise=0, refund_window_days=0)


def allowed_tools[T](rules: PolicyRules, agent: str, tools: dict[str, T]) -> dict[str, T]:
    """The tools an agent may use, to offer to its model. What a model is offered is only
    a convenience; run_tool() still asks the policy about every call."""
    allowed = rules.tools_by_agent.get(agent, [])
    return {name: tool for name, tool in tools.items() if name in allowed}


@dataclass(frozen=True)
class PolicyResult:
    decision: PolicyDecision
    rule: str  # which rule decided, e.g. "over_refund_limit"; for the audit trail
    reason: str  # one sentence, safe for the model and the customer to read


@dataclass(frozen=True)
class OrderFacts:
    """What the store says about an order, fetched by code for money actions."""

    status: str
    delivered_on: date | None  # the Indian calendar day of the last delivery, if any
    refundable_paise: int
    # Every shipment status on the order (Step 8.2), e.g. {"damaged"}: what the carrier
    # recorded, the only reason for a refund the store can vouch for.
    shipment_statuses: frozenset[str] = frozenset()


def check(
    rules: PolicyRules,
    agent: str,
    tool: str,
    args: dict[str, Any],
    facts: OrderFacts | None,
    today: date,
    *,
    customer: str | None = None,
    owner: str | None = None,
    flagged: bool = False,
) -> PolicyResult:
    """The decision for one tool call. Pure: same inputs, same answer, nothing fetched.
    `facts` must be given for action tools; without them the answer is deny.

    Step 6.3: `customer` is the run's verified customer (None: no customer, as in the CLI
    without --customer, so ownership isn't checked); `owner` is the store's customer email
    on the order, None if it couldn't be read. `flagged`: the message was flagged as
    suspicious, so an action that would be allowed waits for a person instead."""
    if tool not in rules.tools_by_agent.get(agent, []):
        return PolicyResult(DENY, "not_your_tool", f"The {agent} agent may not use {tool}.")
    if customer is not None and "order_number" in args:
        if owner is None:
            return PolicyResult(DENY, "facts_unavailable", "The order couldn't be checked.")
        if owner.strip().casefold() != customer.strip().casefold():
            return PolicyResult(DENY, "not_your_order", "This order isn't the customer's.")
    result = _check_tool(rules, tool, args, facts, today)
    if flagged and result.decision == ALLOW and tool in ACTION_TOOLS:
        return PolicyResult(
            NEEDS_APPROVAL,
            "flagged_message",
            "This request needs a colleague's check before anything is changed.",
        )
    return result


def _check_tool(
    rules: PolicyRules, tool: str, args: dict[str, Any], facts: OrderFacts | None, today: date
) -> PolicyResult:
    if tool in rules.always_approve:
        return PolicyResult(
            NEEDS_APPROVAL, "always_approve", f"{tool} always needs a colleague's approval."
        )
    if tool not in ACTION_TOOLS:
        return PolicyResult(ALLOW, "allowed_tool", f"{tool} only reads.")
    if facts is None:
        return PolicyResult(DENY, "facts_unavailable", "The order's details couldn't be checked.")
    if tool == REFUND_TOOL:
        return _check_refund(rules, args, facts, today)
    return _check_cancel(facts)


def _check_refund(
    rules: PolicyRules, args: dict[str, Any], facts: OrderFacts, today: date
) -> PolicyResult:
    asked = args.get("amount_paise")
    amount = facts.refundable_paise if asked is None else int(asked)
    if facts.refundable_paise <= 0:
        return PolicyResult(DENY, "nothing_to_refund", "Nothing is left to refund on this order.")
    if amount > facts.refundable_paise:
        return PolicyResult(
            DENY, "exceeds_refundable", "That is more than what can still be refunded."
        )
    if facts.delivered_on is None:
        return PolicyResult(
            NEEDS_APPROVAL,
            "not_delivered",
            "The order hasn't been delivered, so a refund needs a colleague's check.",
        )
    days = (today - facts.delivered_on).days
    if days > rules.refund_window_days:
        return PolicyResult(
            DENY,
            "outside_refund_window",
            f"It was delivered {days} days ago; refunds are possible within "
            f"{rules.refund_window_days} days of delivery.",
        )
    if amount > rules.refund_auto_limit_paise:
        return PolicyResult(
            NEEDS_APPROVAL,
            "over_refund_limit",
            "Refunds of this size need a colleague's approval.",
        )
    if not facts.shipment_statuses & set(rules.instant_refund_reasons):
        return PolicyResult(
            NEEDS_APPROVAL,
            "no_recorded_reason",
            "Nothing on the order shows it arrived damaged or was lost, so a refund needs "
            "a colleague's check (usually after the item is returned).",
        )
    return PolicyResult(
        ALLOW, "within_refund_rules", "Within the limit and window, for a recorded carrier problem."
    )


def _check_cancel(facts: OrderFacts) -> PolicyResult:
    if facts.status == "cancelled":
        return PolicyResult(DENY, "already_cancelled", "The order is already cancelled.")
    if facts.status in SHIPPED_STATUSES:
        return PolicyResult(
            DENY, "already_shipped", "The order has shipped, so it can't be cancelled."
        )
    return PolicyResult(ALLOW, "not_shipped", "The order hasn't shipped yet.")


# --- Around check(): facts, failing closed, recording ------------------------------------


@dataclass(frozen=True)
class ToolCallRecord:
    """One tool call and its outcome, for the audit trail (`tool_calls`)."""

    agent: str
    tool: str
    arguments: dict[str, Any]
    decision: PolicyDecision
    rule: str
    status: str  # a ToolCallStatus value: executed, rejected or failed
    result: dict[str, Any]
    started_at: datetime
    finished_at: datetime
    approval_id: uuid.UUID | None = None  # a call that waited for a person (Step 6.2)


Recorder = Callable[[ToolCallRecord], Awaitable[None]]


class Policy(Protocol):
    """What run_tool() needs: a decision before the call, a person's decision when the
    policy asks for one, and a record after it."""

    async def decide(self, agent: str, tool: str, args: BaseModel) -> PolicyResult: ...

    async def ask_person(self, request: ApprovalRequest) -> ApprovalDecision | None:
        """A person's decision (Step 6.2). Pauses the run until there is one. None: this
        run can't pause (no checkpointer), so the model is told a colleague will review."""
        ...

    async def record(self, call: ToolCallRecord) -> None: ...


@dataclass
class RunFlag:
    """Why this run's message was flagged as suspicious (Step 6.3), or None. Shared with
    the worker: it is set when triage flags the message (or already, on a resume), and
    every later decision of the run reads it."""

    reason: str | None = None


class StorePolicy:
    """A tenant's rules, with facts fetched from its store. One per run. `customer` is the
    run's verified customer email (None: ownership isn't checked)."""

    def __init__(
        self,
        rules: PolicyRules,
        store: StoreClient,
        *,
        today: date | None = None,
        recorder: Recorder | None = None,
        approver: Approver | None = None,
        customer: str | None = None,
        flag: RunFlag | None = None,
    ):
        self.rules = rules
        self.store = store
        self.today = today
        self.recorder = recorder
        self.approver = approver
        self.customer = customer
        self.flag = flag or RunFlag()

    async def decide(self, agent: str, tool: str, args: BaseModel) -> PolicyResult:
        today = self.today or datetime.now(IST).date()
        values = _plain(args)
        may_use = tool in self.rules.tools_by_agent.get(agent, [])
        number = str(values.get("order_number", "")).upper()
        owner = None
        # Fetch only when the agent may use the tool at all: a denied agent learns nothing.
        if may_use and self.customer is not None and number:
            try:
                owner = str((await self.store.get_order(number))["customer_email"])
            except OrderNotFound:
                return PolicyResult(DENY, "order_not_found", f"No order {number}.")
            except Exception:  # store down, a bug: no owner means no access
                logger.warning("No owner for %s by %s; denying", tool, agent, exc_info=True)
        facts = None
        owns = self.customer is None or (
            owner is not None and owner.casefold() == self.customer.casefold()
        )
        if tool in ACTION_TOOLS and may_use and owns:
            try:
                facts = await order_facts(self.store, number)
            except Exception:  # not found, store down, a bug: no facts means no action
                logger.warning("No facts for %s by %s; denying", tool, agent, exc_info=True)
        return check(
            self.rules,
            agent,
            tool,
            values,
            facts,
            today,
            customer=self.customer,
            owner=owner,
            flagged=self.flag.reason is not None,
        )

    async def ask_person(self, request: ApprovalRequest) -> ApprovalDecision | None:
        if self.approver is None:
            return None
        return await self.approver.ask(request)

    async def record(self, call: ToolCallRecord) -> None:
        if self.recorder is None:
            return
        try:
            await self.recorder(call)
        except Exception:
            # The customer's conversation goes on; the missing audit row is shouted about.
            logger.exception("Couldn't record the %s call by %s", call.tool, call.agent)


async def order_facts(store: StoreClient, number: str) -> OrderFacts:
    """The order's status, last delivery day and what can still be refunded."""
    shipments = await store.get_shipments(number)
    payments = await store.get_payments(number)
    delivered = [s["delivered_at"] for s in shipments["shipments"] if s["delivered_at"]]
    last = max((datetime.fromisoformat(t) for t in delivered), default=None)
    return OrderFacts(
        status=shipments["order_status"],
        delivered_on=last.astimezone(IST).date() if last else None,
        refundable_paise=int(payments["refundable_paise"]),
        shipment_statuses=frozenset(str(s["status"]) for s in shipments["shipments"]),
    )


def _plain(args: BaseModel) -> dict[str, Any]:
    """The checked arguments as JSON values, computed fields (like a refund's
    `amount_paise`) included."""
    return args.model_dump(mode="json")

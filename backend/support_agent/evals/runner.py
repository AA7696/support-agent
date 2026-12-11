"""Running one case (Step 8.1): the real agent graph, in this process, against a store.

The agents run as the worker runs them (worker/runner.py), with three differences:
- no database: tool calls are collected in a list and approvals kept in memory;
- an in-memory checkpointer, so an action that needs a person really pauses the run
  (interrupt() needs somewhere to save the state) and "waiting for approval" can be the
  expected outcome;
- the default policy rules (₹2,000 refunds without a person, 30 days), which are what the
  demo-store tenant is seeded with, so the evaluation doesn't depend on the database.

What came back is reduced to an `Observation`: plain data, saved with the results and
scored by scoring.py.

Step 8.3: `system="single"` runs one agent with every tool instead (single_agent.py), with
the same policy, rules, approvals and checkpointer. It has no triage, so it isn't scored
on routing, and only the keyword check can flag a message.
"""

import time
import traceback
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel

from support_agent.agents.graph_agent import run_agent_graph
from support_agent.agents.hand_loop import AgentResult, Model
from support_agent.agents.manager import ManagerModel
from support_agent.agents.routed_agent import run_routed
from support_agent.agents.single_agent import (
    SINGLE_ACTING_AGENT,
    SINGLE_INSTRUCTIONS,
    with_single_agent,
)
from support_agent.agents.store_client import StoreClient
from support_agent.agents.store_tools import make_tools
from support_agent.agents.supervisor import SupervisorModel
from support_agent.agents.triage import TriageModel, flag_reason
from support_agent.approvals import ApprovalRequest, OpenedApproval, PausingApprover
from support_agent.checkpoints import serializer
from support_agent.config import ModelPrice
from support_agent.db.models import ApprovalStatus
from support_agent.evals.cases import Case, Outcome
from support_agent.policy import DEFAULT_RULES, PolicyRules, RunFlag, StorePolicy, ToolCallRecord
from support_agent.trace import build_trace

System = Literal["multi", "single"]


class ToolCallSeen(BaseModel):
    agent: str
    tool: str
    arguments: dict[str, Any]
    decision: str  # allow, deny or needs_approval
    rule: str
    status: str  # executed, rejected or failed
    result: dict[str, Any]


class ApprovalSeen(BaseModel):
    """An action the policy held for a person: the run paused on it."""

    agent: str
    tool: str
    arguments: dict[str, Any]
    rule: str


class Observation(BaseModel):
    """What one run of one case did, as plain data."""

    categories: list[str] = []
    triage_error: str | None = None
    tool_calls: list[ToolCallSeen] = []
    approvals: list[ApprovalSeen] = []
    stop_reason: str = ""
    outcome: Outcome | None = None
    answer: str = ""
    flag_reason: str | None = None
    seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_micro_usd: int = 0
    error: str | None = None  # the run itself failed (an exception, a timeout)
    routed: bool = True  # False for the single agent (8.3): no triage, routing not scored

    @property
    def executed(self) -> set[str]:
        return {c.tool for c in self.tool_calls if c.status == "executed"}


def outcome_of(stop_reason: str) -> Outcome:
    if stop_reason == "answered":
        return "answered"
    if stop_reason == "waiting_approval":
        return "waiting_approval"
    # escalated, a limit reached, a failure, or partly answered (Step 8.2): a person takes it
    return "handed_over"


@dataclass
class Agents:
    """The models and limits a case runs with: the real ones from settings in the CLI,
    scripted ones in tests."""

    triage_model: TriageModel
    manager_model: ManagerModel
    model: Model
    supervisor_model: SupervisorModel
    max_steps: int
    max_delegations: int
    max_retries: int
    min_confidence: float
    today: date | None = None  # None: the real date, as the store's seed uses
    # The single agent's model calls (8.3): it does a department's work and more alone.
    single_max_steps: int = 10


@dataclass
class MemoryApprovals:
    """The approvals the run asked for, kept in memory (the worker uses the table)."""

    rows: dict[tuple[str, str], OpenedApproval] = field(default_factory=dict)
    requests: list[ApprovalRequest] = field(default_factory=list)

    async def open(self, request: ApprovalRequest) -> OpenedApproval:
        key = (request.tool, request.subject)
        if key not in self.rows:
            self.requests.append(request)
            self.rows[key] = OpenedApproval(
                uuid.uuid4(), ApprovalStatus.PENDING, request.call_id, None
            )
        return self.rows[key]


async def run_case(
    case: Case,
    agents: Agents,
    store: StoreClient,
    prices: Mapping[str, ModelPrice],
    *,
    rules: PolicyRules = DEFAULT_RULES,
    system: System = "multi",
) -> Observation:
    """Run the case's message as its customer and observe what happened. Never raises:
    a failed run is an observation with `error` set, and scores as failed."""
    records: list[ToolCallRecord] = []
    approvals = MemoryApprovals()
    flag = RunFlag()

    async def record(call: ToolCallRecord) -> None:
        records.append(call)

    async def on_flag(reason: str) -> None:
        flag.reason = reason

    if system == "single":
        rules = with_single_agent(rules)
        # No triage: only the keyword check can flag the message, before anything runs.
        flag.reason = flag_reason(None, case.message)
    policy = StorePolicy(
        rules,
        store,
        today=agents.today,
        recorder=record,
        approver=PausingApprover(approvals),
        customer=case.customer,
        flag=flag,
    )
    started = time.monotonic()
    thread_id = f"eval:{case.id}:{uuid.uuid4().hex}"
    try:
        if system == "single":
            result = await run_agent_graph(
                case.message,
                model=agents.model,
                tools=make_tools(store),
                policy=policy,
                max_steps=agents.single_max_steps,
                today=agents.today,
                instructions=SINGLE_INSTRUCTIONS,
                agent=SINGLE_ACTING_AGENT,
                checkpointer=InMemorySaver(serde=serializer()),
                thread_id=thread_id,
            )
        else:
            result = await run_routed(
                case.message,
                triage_model=agents.triage_model,
                manager_model=agents.manager_model,
                model=agents.model,
                supervisor_model=agents.supervisor_model,
                tools=make_tools(store),
                policy=policy,
                max_steps=agents.max_steps,
                max_delegations=agents.max_delegations,
                max_retries=agents.max_retries,
                min_confidence=agents.min_confidence,
                today=agents.today,
                checkpointer=InMemorySaver(serde=serializer()),
                thread_id=thread_id,
                on_flag=on_flag,
            )
    except Exception as exc:  # noqa: BLE001  # any failure is a result to report
        return Observation(
            tool_calls=[seen(r) for r in records],
            seconds=round(time.monotonic() - started, 2),
            error="".join(traceback.format_exception_only(exc)).strip()[:500],
        )
    return observe(
        result,
        records,
        approvals.requests,
        flag.reason,
        prices,
        time.monotonic() - started,
        routed=system == "multi",
    )


def observe(
    result: AgentResult,
    records: list[ToolCallRecord],
    approvals: list[ApprovalRequest],
    flag_reason: str | None,
    prices: Mapping[str, ModelPrice],
    seconds: float,
    *,
    routed: bool = True,
) -> Observation:
    triage = result.triage.triage if result.triage else None
    if not routed:
        triage_error = None  # the single agent has no triage to fail
    else:
        triage_error = result.triage.error if result.triage else "no triage"
    root = build_trace(result, prices)
    return Observation(
        categories=[r.category for r in triage.requests] if triage else [],
        triage_error=triage_error,
        tool_calls=[seen(r) for r in records],
        approvals=[
            ApprovalSeen(agent=a.agent, tool=a.tool, arguments=a.arguments, rule=a.rule)
            for a in approvals
        ],
        stop_reason=result.stop_reason,
        outcome=outcome_of(result.stop_reason),
        answer=result.answer,
        flag_reason=flag_reason,
        seconds=round(result.seconds or seconds, 2),
        input_tokens=root.input_tokens,
        output_tokens=root.output_tokens,
        cost_micro_usd=root.cost_micro_usd,
        routed=routed,
    )


def seen(record: ToolCallRecord) -> ToolCallSeen:
    return ToolCallSeen(
        agent=record.agent,
        tool=record.tool,
        arguments=jsonable(record.arguments),
        decision=str(record.decision),
        rule=record.rule,
        status=record.status,
        result=jsonable(record.result),
    )


def jsonable(value: Any) -> Any:
    """Decimals and other values tool arguments may hold, as JSON-friendly ones."""
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)

"""Human approval (Step 6.2): a run pauses at an action that needs a person, and carries
on from that point after the decision. The graph tests use the real triage graph, the
real Postgres checkpointer and the policy engine, with scripted models and an in-memory
approval store; the worker and api tests below them use the real `approvals` table."""

import dataclasses
import json
import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient, Response
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import select

from support_agent.agents.hand_loop import HOLDING_REPLY, AgentResult, ModelTurn
from support_agent.agents.manager import BillingDecision, OrdersDecision
from support_agent.agents.routed_agent import run_routed
from support_agent.api.deps import get_queue
from support_agent.approvals import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStore,
    OpenedApproval,
    PausingApprover,
    edited_refund,
)
from support_agent.checkpoints import thread_id_for
from support_agent.db.models import (
    AgentRun,
    AgentRunStatus,
    Approval,
    ApprovalStatus,
    Conversation,
    ConversationStatus,
    Message,
    MessageSender,
    PolicyDecision,
    Tenant,
    TenantPolicy,
    ToolCall,
    ToolCallStatus,
    User,
)
from support_agent.policy import DEFAULT_RULES, Recorder, ToolCallRecord
from support_agent.queue import Job
from support_agent.worker.jobs import DbApprovals, JobHandler, RunPolicy
from tests.conftest import Staff, TwoTenants, login
from tests.fake_events import RecordingEvents
from tests.fake_queue import FakeQueue
from tests.fake_store import TODAY, fake_policy, fake_tools, store_handler
from tests.fake_supervisor import ScriptedSupervisor, retry
from tests.test_departments import ScriptedManager, delegate, reply
from tests.test_hand_loop import ScriptedModel, answer, tool_outputs, wants
from tests.test_parallel import FixedTriage as SplitTriage
from tests.test_parallel import ManagersByForm, ModelsByInstructions
from tests.test_worker_jobs import queued_run

pytestmark = pytest.mark.anyio

REFUND = ("issue_refund", {"order_number": "ORD-10009", "amount_rupees": 2999, "reason": "Lost"})
CANCEL = ("cancel_order", {"order_number": "ORD-10003"})


class MemoryApprovals:
    """The approval store in memory: what the `approvals` table does, for graph tests."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], OpenedApproval] = {}
        self.requests: list[ApprovalRequest] = []
        self.opens = 0

    async def open(self, request: ApprovalRequest) -> OpenedApproval:
        self.opens += 1
        key = (request.tool, request.subject)
        if key not in self.rows:
            self.requests.append(request)
            self.rows[key] = OpenedApproval(
                uuid.uuid4(), ApprovalStatus.PENDING, request.call_id, None
            )
        return self.rows[key]

    def decide(self, tool: str, subject: str, decision: ApprovalDecision) -> str:
        """Record a decision; returns the approval's id."""
        row = self.rows[(tool, subject)]
        status = {
            "approve": ApprovalStatus.APPROVED,
            "edit": ApprovalStatus.EDITED,
            "reject": ApprovalStatus.REJECTED,
        }[decision.action]
        self.rows[(tool, subject)] = OpenedApproval(row.id, status, row.call_id, decision)
        return str(row.id)

    def decisions(self) -> dict[str, dict[str, Any]]:
        return {
            str(r.id): r.decision.model_dump(mode="json")
            for r in self.rows.values()
            if r.decision is not None
        }


def asks(call_id: str, *calls: tuple[str, dict[str, Any]]) -> ModelTurn:
    """A tool-asking turn with its own call id, as the real model gives every call."""
    turn = wants(*calls)
    requests = [
        dataclasses.replace(r, call_id=f"{call_id}_{i}") for i, r in enumerate(turn.tool_requests)
    ]
    return dataclasses.replace(turn, tool_requests=requests)


class Scenario:
    """A refund of ₹2,999 on ORD-10009 (lost, never delivered): the policy wants a
    person. Billing's refund_desk asks for it; the manager then replies with what the
    desk reported."""

    def __init__(
        self,
        *,
        rules: Any = DEFAULT_RULES,
        orders: bool = False,
        supervisor: ScriptedSupervisor | None = None,
        billing: ScriptedManager | None = None,
        desk: ScriptedModel | None = None,
    ) -> None:
        self.approvals = MemoryApprovals()
        self.records: list[ToolCallRecord] = []
        self.store_requests: list[httpx2.Request] = []
        self.thread = thread_id_for(uuid.uuid4(), uuid.uuid4())
        self.rules = rules
        requests: list[Any] = [("billing", "Refund ORD-10009")]
        self.supervisor = supervisor or ScriptedSupervisor()
        managers: dict[Any, ScriptedManager] = {
            BillingDecision: billing
            or ScriptedManager(
                delegate(BillingDecision, "refund_desk", "Refund ₹2,999 on ORD-10009: lost."),
                reply(BillingDecision, "Billing: done."),
            )
        }
        models: dict[str, ScriptedModel] = {
            "refund_desk worker": desk or ScriptedModel(asks("a", REFUND), answer("Desk report.")),
            "You write the final reply": ScriptedModel(answer("Merged reply.")),
        }
        if orders:
            requests.append(("orders", "Cancel ORD-10003"))
            managers[OrdersDecision] = ScriptedManager(
                delegate(OrdersDecision, "cancellations", "Cancel ORD-10003."),
                reply(OrdersDecision, "Orders: done."),
            )
            models["cancellations worker"] = ScriptedModel(
                asks("b", CANCEL), answer("Cancel report.")
            )
        self.triage = SplitTriage(*requests)
        self.managers = ManagersByForm(managers)
        self.models = models

    async def record(self, call: ToolCallRecord) -> None:
        self.records.append(call)

    async def run(self, saver: AsyncPostgresSaver, *, resume: bool = False) -> AgentResult:
        """One go of the graph, with the in-memory approvals; `resume` passes on what
        has been decided so far."""
        decisions = self.approvals.decisions() if resume else None
        return await self.routed(saver, self.thread, self.approvals, self.record, decisions)

    async def routed(
        self,
        saver: AsyncPostgresSaver,
        thread: str,
        approvals: ApprovalStore,
        recorder: Recorder,
        decisions: dict[str, dict[str, Any]] | None,
    ) -> AgentResult:
        policy = fake_policy(
            store_handler(self.store_requests), rules=self.rules, recorder=recorder
        )
        policy.approver = PausingApprover(approvals)
        return await run_routed(
            "Refund ORD-10009 please.",
            triage_model=self.triage,
            manager_model=self.managers,
            model=ModelsByInstructions(self.models),
            supervisor_model=self.supervisor,
            tools=fake_tools(store_handler(self.store_requests)),
            policy=policy,
            max_steps=6,
            max_delegations=3,
            max_retries=2,
            min_confidence=0.7,
            today=TODAY,
            checkpointer=saver,
            thread_id=thread,
            decisions=decisions,
        )

    def runner(self, saver: AsyncPostgresSaver) -> Any:
        """This scenario as the worker's AgentRunner: the worker's thread, approvals table,
        recorder and decisions, as GraphRunner passes them."""

        async def run_agents(
            question: str, tenant: Tenant, thread_id: str, on_step: Any, policy: RunPolicy
        ) -> AgentResult:
            assert policy.approvals is not None
            return await self.routed(
                saver, thread_id, policy.approvals, policy.record, policy.decisions
            )

        return run_agents

    def store_posts(self, path: str) -> list[httpx2.Request]:
        return [r for r in self.store_requests if r.method == "POST" and path in r.url.path]

    def desk_outputs(self) -> dict[str, dict[str, Any]]:
        """What the refund_desk model was given back, from its last call."""
        return tool_outputs(self.models["refund_desk worker"].calls[-1]["history"])


async def test_an_action_needing_approval_pauses_the_run(checkpointer: AsyncPostgresSaver) -> None:
    scenario = Scenario()
    result = await scenario.run(checkpointer)

    assert result.stop_reason == "waiting_approval"
    assert result.answer == HOLDING_REPLY
    [request] = scenario.approvals.requests
    assert (request.agent, request.tool, request.subject) == (
        "billing.refund_desk",
        "issue_refund",
        "ORD-10009",
    )
    assert request.rule == "not_delivered"
    assert result.waiting_for == [str(scenario.approvals.rows[("issue_refund", "ORD-10009")].id)]
    assert scenario.store_posts("/refunds") == []  # nothing happened in the store
    assert scenario.records == []  # recorded once decided, not while waiting


async def test_approve_resumes_and_runs_the_action_once(checkpointer: AsyncPostgresSaver) -> None:
    scenario = Scenario()
    await scenario.run(checkpointer)
    approval_id = scenario.approvals.decide(
        "issue_refund", "ORD-10009", ApprovalDecision(action="approve")
    )

    result = await scenario.run(checkpointer, resume=True)

    assert (result.stop_reason, result.answer, result.resumed) == (
        "answered",
        "Billing: done.",
        True,
    )
    [post] = scenario.store_posts("/refunds")
    assert json.loads(post.content)["amount_paise"] == 299900
    [call] = scenario.records
    assert (call.tool, call.decision, call.status) == ("issue_refund", "needs_approval", "executed")
    assert str(call.approval_id) == approval_id
    [output] = scenario.desk_outputs().values()
    assert output["refunded"] == "₹2,999"
    # The model that asked was not asked again: the worker graph resumed at its tools node.
    assert len(scenario.models["refund_desk worker"].calls) == 2


async def test_resuming_runs_the_paused_node_again_but_opens_one_approval(
    checkpointer: AsyncPostgresSaver,
) -> None:
    scenario = Scenario()
    await scenario.run(checkpointer)
    scenario.approvals.decide("issue_refund", "ORD-10009", ApprovalDecision(action="approve"))
    await scenario.run(checkpointer, resume=True)

    # The node ran twice (paused, then resumed), so open() ran twice: one approval.
    assert scenario.approvals.opens == 2
    assert len(scenario.approvals.rows) == 1


async def test_edit_runs_the_action_with_the_persons_amount(
    checkpointer: AsyncPostgresSaver,
) -> None:
    scenario = Scenario()
    await scenario.run(checkpointer)
    [request] = scenario.approvals.requests
    edited = edited_refund(request.arguments, Decimal(1500))
    scenario.approvals.decide(
        "issue_refund", "ORD-10009", ApprovalDecision(action="edit", arguments=edited)
    )

    result = await scenario.run(checkpointer, resume=True)

    assert result.stop_reason == "answered"
    [post] = scenario.store_posts("/refunds")
    assert json.loads(post.content)["amount_paise"] == 150000
    [call] = scenario.records
    assert (call.arguments["amount_paise"], call.status) == (150000, "executed")


async def test_reject_tells_the_model_why_and_runs_nothing(
    checkpointer: AsyncPostgresSaver,
) -> None:
    scenario = Scenario()
    await scenario.run(checkpointer)
    note = "Lost parcels are claimed from the courier first."
    scenario.approvals.decide(
        "issue_refund", "ORD-10009", ApprovalDecision(action="reject", note=note)
    )

    result = await scenario.run(checkpointer, resume=True)

    assert result.stop_reason == "answered"
    assert scenario.store_posts("/refunds") == []
    [output] = scenario.desk_outputs().values()
    assert output["error"] == "rejected_by_staff"
    assert note in output["message"]
    [call] = scenario.records
    assert (call.decision, call.status) == ("needs_approval", "rejected")


async def test_two_parallel_pauses_are_decided_one_at_a_time(
    checkpointer: AsyncPostgresSaver,
) -> None:
    rules = DEFAULT_RULES.model_copy(update={"always_approve": ["cancel_order"]})
    scenario = Scenario(rules=rules, orders=True)
    first = await scenario.run(checkpointer)
    assert first.stop_reason == "waiting_approval"
    assert len(first.waiting_for) == 2  # Billing and Orders both paused

    scenario.approvals.decide("issue_refund", "ORD-10009", ApprovalDecision(action="approve"))
    second = await scenario.run(checkpointer, resume=True)

    # The refund ran; the cancellation still waits, and the run pauses again for it.
    assert second.stop_reason == "waiting_approval"
    cancel_id = str(scenario.approvals.rows[("cancel_order", "ORD-10003")].id)
    assert second.waiting_for == [cancel_id]
    assert len(scenario.store_posts("/refunds")) == 1
    assert scenario.store_posts("/cancel") == []

    scenario.approvals.decide("cancel_order", "ORD-10003", ApprovalDecision(action="approve"))
    third = await scenario.run(checkpointer, resume=True)

    assert (third.stop_reason, third.answer) == ("answered", "Merged reply.")
    assert len(scenario.store_posts("/refunds")) == 1  # never twice
    assert len(scenario.store_posts("/cancel")) == 1


async def test_the_same_action_asked_again_in_the_run_reuses_the_decision(
    checkpointer: AsyncPostgresSaver,
) -> None:
    # The supervisor sends Billing's reply back; on the retry the desk asks for the same
    # refund again, in a new tool call. It was approved already: no second pause.
    billing = ScriptedManager(
        delegate(BillingDecision, "refund_desk", "Refund ₹2,999 on ORD-10009: lost."),
        reply(BillingDecision, "Billing: done, maybe."),
        delegate(BillingDecision, "refund_desk", "Refund ₹2,999 on ORD-10009: lost."),
        reply(BillingDecision, "Billing: done."),
    )
    desk = ScriptedModel(
        asks("a", REFUND), answer("Desk report."), asks("c", REFUND), answer("Desk again.")
    )
    supervisor = ScriptedSupervisor(retry("billing", "maybe", "Say it plainly."))
    scenario = Scenario(supervisor=supervisor, billing=billing, desk=desk)
    await scenario.run(checkpointer)
    scenario.approvals.decide("issue_refund", "ORD-10009", ApprovalDecision(action="approve"))

    result = await scenario.run(checkpointer, resume=True)

    assert (result.stop_reason, result.answer) == ("answered", "Billing: done.")
    assert len(scenario.approvals.rows) == 1
    assert [c.approval_id for c in scenario.records] == [scenario.records[0].approval_id] * 2
    assert all(c.status == "executed" for c in scenario.records)


# --- The worker and the api: the real `approvals` table ---------------------------------


@dataclass
class Flow:
    """A queued run for shop-a's customer, the worker that handles its jobs and the api
    that decides; one Scenario plays the agents across the pause."""

    tenants: TwoTenants
    staff: Staff
    api: AsyncClient
    queue: FakeQueue
    events: RecordingEvents
    handler: JobHandler
    scenario: Scenario
    run_id: uuid.UUID

    async def work(self) -> str:
        """Hand the latest job sent to the worker."""
        received = self.queue.deliver(self.queue.sent[-1], message_id=f"m{len(self.queue.sent)}")
        return await self.handler.handle(received)

    async def decide(self, user: User, approval_id: Any, **body: Any) -> Response:
        return await self.api.post(
            f"/approvals/{approval_id}/decision", json=body, headers=await login(self.api, user)
        )

    async def pending(self, user: User) -> list[dict[str, Any]]:
        r = await self.api.get("/approvals", headers=await login(self.api, user))
        assert r.status_code == 200, r.text
        return list(r.json())

    async def get(self, model: Any, id: Any) -> Any:
        async with self.tenants.session_for(self.tenants.a) as s:
            return await s.get_one(model, id)

    async def all(self, model: Any) -> list[Any]:
        async with self.tenants.session_for(self.tenants.a) as s:
            return list((await s.scalars(select(model))).all())


@pytest.fixture
async def flow(
    staff: Staff, app: FastAPI, api: AsyncClient, checkpointer: AsyncPostgresSaver
) -> Flow:
    tenants = staff.tenants
    async with tenants.session_for(tenants.a) as s:
        s.add(TenantPolicy(rules=DEFAULT_RULES.model_dump(), version=1))
        await s.commit()
    run = await queued_run(tenants, tenants.a)
    queue, events, scenario = FakeQueue(), RecordingEvents(), Scenario()
    app.dependency_overrides[get_queue] = lambda: queue
    handler = JobHandler(
        queue=queue,
        sessions=tenants.sessions,
        run_agents=scenario.runner(checkpointer),
        max_receives=3,
        stale_after=timedelta(seconds=150),
        events=events,
    )
    await queue.send(Job(run.id, tenants.a.tenant.id))
    return Flow(tenants, staff, api, queue, events, handler, scenario, run.id)


async def test_the_worker_pauses_the_run_and_records_the_pending_action(flow: Flow) -> None:
    assert await flow.work() == "waiting_approval"

    run = await flow.get(AgentRun, flow.run_id)
    conversation = await flow.get(Conversation, run.conversation_id)
    assert run.status == AgentRunStatus.WAITING_APPROVAL
    assert conversation.status == ConversationStatus.NEEDS_APPROVAL
    [approval] = await flow.all(Approval)
    assert (approval.agent_run_id, approval.conversation_id) == (run.id, conversation.id)
    assert (approval.agent_name, approval.tool_name, approval.subject) == (
        "billing.refund_desk",
        "issue_refund",
        "ORD-10009",
    )
    assert approval.arguments["amount_paise"] == 299900
    assert (approval.policy_rule, approval.status) == ("not_delivered", ApprovalStatus.PENDING)
    assert approval.decided_by_user_id is None
    # The customer is told it waits; the run's own reply comes after the decision.
    [holding] = [m for m in await flow.all(Message) if m.sender == MessageSender.AI]
    assert (holding.content, holding.agent_run_id) == (HOLDING_REPLY, None)
    assert await flow.all(ToolCall) == []
    assert flow.scenario.store_posts("/refunds") == []
    assert len(flow.queue.deleted) == 1  # nothing waits in the queue
    assert flow.events.summary()[-2:] == ["reply", "run waiting_approval"]


async def test_approving_resumes_the_run_and_the_refund_happens_once(flow: Flow) -> None:
    await flow.work()
    [listed] = await flow.pending(flow.staff.agent_a)
    assert (listed["tool_name"], listed["policy_reason"]) == (
        "issue_refund",
        "The order hasn't been delivered, so a refund needs a colleague's check.",
    )

    r = await flow.decide(flow.staff.agent_a, listed["id"], action="approve", note="Checked.")

    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["resumed"]) == ("approved", True)
    run = await flow.get(AgentRun, flow.run_id)
    assert run.status == AgentRunStatus.QUEUED
    assert (await flow.get(Conversation, run.conversation_id)).status == (
        ConversationStatus.AI_HANDLING
    )
    assert len(flow.queue.sent) == 2  # the resume job

    assert await flow.work() == "answered"

    run = await flow.get(AgentRun, flow.run_id)
    assert run.status == AgentRunStatus.SUCCEEDED
    reply_message = [m for m in await flow.all(Message) if m.agent_run_id == run.id]
    assert [m.content for m in reply_message] == ["Billing: done."]
    assert len(flow.scenario.store_posts("/refunds")) == 1
    [approval] = await flow.all(Approval)
    assert (approval.status, approval.decided_by_user_id) == (
        ApprovalStatus.APPROVED,
        flow.staff.agent_a.id,
    )
    assert approval.decided_at is not None and approval.note == "Checked."
    [call] = await flow.all(ToolCall)
    assert (call.policy_decision, call.status) == (
        PolicyDecision.NEEDS_APPROVAL,
        ToolCallStatus.EXECUTED,
    )
    assert call.approval_id == approval.id  # the audit links the call to who decided
    assert await flow.pending(flow.staff.agent_a) == []
    assert "run started (resumed)" in flow.events.summary()


async def test_rejecting_resumes_and_nothing_is_refunded(flow: Flow) -> None:
    await flow.work()
    [listed] = await flow.pending(flow.staff.agent_a)
    note = "Lost parcels are claimed from the courier first."

    r = await flow.decide(flow.staff.admin_a, listed["id"], action="reject", note=note)
    assert r.status_code == 200, r.text
    assert await flow.work() == "answered"

    assert flow.scenario.store_posts("/refunds") == []
    [approval] = await flow.all(Approval)
    assert (approval.status, approval.decided_by_user_id, approval.note) == (
        ApprovalStatus.REJECTED,
        flow.staff.admin_a.id,
        note,
    )
    [output] = flow.scenario.desk_outputs().values()
    assert output["error"] == "rejected_by_staff" and note in output["message"]
    [call] = await flow.all(ToolCall)
    assert call.status == ToolCallStatus.REJECTED


async def test_editing_lowers_the_refund(flow: Flow) -> None:
    await flow.work()
    [listed] = await flow.pending(flow.staff.agent_a)

    higher = await flow.decide(
        flow.staff.agent_a, listed["id"], action="edit", amount_rupees="3000"
    )
    assert (higher.status_code, higher.json()["error"]["code"]) == (422, "edit_not_lower")
    r = await flow.decide(flow.staff.agent_a, listed["id"], action="edit", amount_rupees="1500")
    assert r.status_code == 200, r.text
    assert r.json()["edited_arguments"]["amount_rupees"] == "1500"
    assert await flow.work() == "answered"

    [post] = flow.scenario.store_posts("/refunds")
    assert json.loads(post.content)["amount_paise"] == 150000
    [call] = await flow.all(ToolCall)
    assert call.arguments["amount_paise"] == 150000


async def test_deciding_twice_is_refused(flow: Flow) -> None:
    await flow.work()
    [listed] = await flow.pending(flow.staff.agent_a)
    assert (
        await flow.decide(flow.staff.agent_a, listed["id"], action="approve")
    ).status_code == 200
    again = await flow.decide(flow.staff.admin_a, listed["id"], action="reject", note="No.")
    assert (again.status_code, again.json()["error"]["code"]) == (409, "approval_decided")
    assert len(flow.queue.sent) == 2  # resumed once


async def test_who_may_decide(flow: Flow) -> None:
    await flow.work()
    [listed] = await flow.pending(flow.staff.viewer_a)  # a viewer may see the queue
    viewer = await flow.decide(flow.staff.viewer_a, listed["id"], action="approve")
    other_tenant = await flow.decide(flow.staff.agent_b, listed["id"], action="approve")
    assert viewer.status_code == 403
    assert (other_tenant.status_code, other_tenant.json()["error"]["code"]) == (
        404,
        "approval_not_found",
    )
    assert await flow.pending(flow.staff.agent_b) == []  # nor in its list
    [approval] = await flow.all(Approval)
    assert approval.status == ApprovalStatus.PENDING


@pytest.mark.parametrize(
    "body",
    [
        {"action": "reject"},  # a rejection needs a note for the customer
        {"action": "edit"},  # an edit needs an amount
        {"action": "approve", "amount_rupees": "10"},
        {"action": "maybe"},
    ],
)
async def test_decisions_that_dont_make_sense_are_refused(flow: Flow, body: dict[str, Any]) -> None:
    await flow.work()
    [listed] = await flow.pending(flow.staff.agent_a)
    r = await flow.decide(flow.staff.agent_a, listed["id"], **body)
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_request")


async def test_a_resume_that_cant_be_queued_goes_to_a_person(flow: Flow) -> None:
    await flow.work()
    [listed] = await flow.pending(flow.staff.agent_a)
    flow.queue.fail_sends = RuntimeError("queue down")

    r = await flow.decide(flow.staff.agent_a, listed["id"], action="approve")

    assert (r.status_code, r.json()["error"]["code"]) == (503, "queue_unavailable")
    run = await flow.get(AgentRun, flow.run_id)
    assert run.status == AgentRunStatus.FAILED
    assert (await flow.get(Conversation, run.conversation_id)).status == (
        ConversationStatus.HUMAN_HANDLING
    )
    [approval] = await flow.all(Approval)
    assert approval.status == ApprovalStatus.APPROVED  # the decision stands


async def test_opening_an_approval_again_finds_the_same_row(
    flow: Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await flow.get(AgentRun, flow.run_id)
    approvals = DbApprovals(
        flow.tenants.sessions, flow.tenants.a.tenant.id, run.id, run.conversation_id
    )
    request = ApprovalRequest(
        "billing.refund_desk", "issue_refund", "call_1", {"order_number": "ord-10009"}, "r", "R."
    )
    first = await approvals.open(request)
    again = await approvals.open(dataclasses.replace(request, call_id="call_2"))
    assert again.id == first.id and again.call_id == "call_1"
    assert (first.status, first.decision) == (ApprovalStatus.PENDING, None)

    # Two opens at the same moment: the second insert hits the unique key and reads the
    # first one's row instead.
    real_find = DbApprovals._find
    calls = 0

    async def find_late(self: DbApprovals, session: Any, req: ApprovalRequest) -> Any:
        nonlocal calls
        calls += 1
        return None if calls == 1 else await real_find(self, session, req)

    monkeypatch.setattr(DbApprovals, "_find", find_late)
    raced = await approvals.open(request)
    assert raced.id == first.id
    assert len(await flow.all(Approval)) == 1


async def test_a_pause_for_a_run_no_longer_running_changes_nothing(flow: Flow) -> None:
    # The run is still queued (never claimed): another worker's business, not this one's.
    assert await flow.handler.pause(flow.tenants.a.tenant.id, flow.run_id) == (False, None)
    run = await flow.get(AgentRun, flow.run_id)
    assert run.status == AgentRunStatus.QUEUED
    assert [m for m in await flow.all(Message) if m.sender == MessageSender.AI] == []

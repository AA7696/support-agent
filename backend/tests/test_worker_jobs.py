"""Handling one job (Step 5.1): claim, run, save, delete, and what happens when a job
arrives twice or the agents fail. Real database (rolled back), fake queue, fake agents."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from support_agent.agents.hand_loop import HANDOVER_REPLY, AgentResult
from support_agent.checkpoints import thread_id_for
from support_agent.db.models import (
    AgentRun,
    AgentRunStatus,
    Conversation,
    ConversationStatus,
    Message,
    MessageSender,
    PolicyDecision,
    Tenant,
    TenantPolicy,
    ToolCall,
    ToolCallStatus,
)
from support_agent.events import EventPublisher, NoEvents, ReplyEvent, StepCallback
from support_agent.policy import DEFAULT_RULES, NO_RULES, ToolCallRecord
from support_agent.queue import Job
from support_agent.worker.jobs import JobHandler, RunPolicy
from tests.conftest import TenantData, TwoTenants
from tests.fake_events import RecordingEvents
from tests.fake_queue import FakeQueue

pytestmark = pytest.mark.anyio


class FakeAgents:
    """Answers with the given results in order (an exception: raised); records the calls.
    Before each, reports `steps` (agent, node) to on_step, as the graph does."""

    def __init__(
        self,
        *results: AgentResult | Exception,
        steps: tuple[tuple[str, str], ...] = (),
        tool_calls: tuple[ToolCallRecord, ...] = (),
    ):
        self.results = list(results)
        self.steps = steps
        self.tool_calls = tool_calls
        self.calls: list[tuple[str, str]] = []
        self.thread_ids: list[str] = []
        self.policies: list[RunPolicy] = []

    async def __call__(
        self,
        question: str,
        tenant: Tenant,
        thread_id: str,
        on_step: StepCallback,
        policy: RunPolicy,
    ) -> AgentResult:
        self.calls.append((question, tenant.slug))
        self.thread_ids.append(thread_id)
        self.policies.append(policy)
        for call in self.tool_calls:
            await policy.record(call)
        for agent, node in self.steps:
            await on_step(agent, node)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def answered(text: str = "It arrives tomorrow.") -> AgentResult:
    return AgentResult(text, "answered")


@dataclass
class Setup:
    tenants: TwoTenants
    queue: FakeQueue
    job: Job

    def handler(
        self, agents: FakeAgents, max_receives: int = 3, events: EventPublisher | None = None
    ) -> JobHandler:
        return JobHandler(
            queue=self.queue,
            sessions=self.tenants.sessions,
            run_agents=agents,
            max_receives=max_receives,
            stale_after=timedelta(seconds=150),
            events=events or NoEvents(),
        )

    async def run(self) -> AgentRun:
        async with self.tenants.session_for(self.tenants.a) as s:
            return await s.get_one(AgentRun, self.job.agent_run_id)

    async def conversation(self) -> Conversation:
        async with self.tenants.session_for(self.tenants.a) as s:
            return await s.get_one(Conversation, self.tenants.a.conversation.id)

    async def replies(self) -> list[Message]:
        async with self.tenants.session_for(self.tenants.a) as s:
            rows = await s.scalars(select(Message).where(Message.sender == MessageSender.AI))
            return list(rows)


async def queued_run(tenants: TwoTenants, data: TenantData) -> AgentRun:
    """A queued run for the customer's message in `data`'s conversation, as the api makes."""
    async with tenants.session_for(data) as s:
        trigger = await s.scalar(
            select(Message).where(Message.conversation_id == data.conversation.id)
        )
        assert trigger is not None
        run = AgentRun(conversation_id=data.conversation.id, trigger_message_id=trigger.id)
        s.add(run)
        await s.commit()
        return run


@pytest.fixture
async def setup(two_tenants: TwoTenants) -> Setup:
    run = await queued_run(two_tenants, two_tenants.a)
    return Setup(two_tenants, FakeQueue(), Job(run.id, two_tenants.a.tenant.id))


# --- The normal path -------------------------------------------------------------------


async def test_a_job_is_answered_saved_and_deleted(setup: Setup) -> None:
    agents = FakeAgents(answered())
    received = setup.queue.deliver(setup.job)
    assert await setup.handler(agents).handle(received) == "answered"

    assert agents.calls == [("Where is my shop-a order?", "shop-a")]  # the trigger, its tenant
    # Its progress is saved under the run's own thread, named with the tenant (Step 5.2).
    assert agents.thread_ids == [thread_id_for(setup.job.tenant_id, setup.job.agent_run_id)]
    [reply] = await setup.replies()
    assert (reply.content, reply.agent_run_id) == ("It arrives tomorrow.", setup.job.agent_run_id)
    run = await setup.run()
    assert run.status == AgentRunStatus.SUCCEEDED
    assert run.started_at is not None and run.finished_at is not None
    assert setup.queue.deleted == [received.receipt_handle]
    assert (await setup.conversation()).status == ConversationStatus.AI_HANDLING


async def test_the_runs_tokens_are_saved(setup: Setup) -> None:
    from support_agent.agents.hand_loop import Step

    result = AgentResult("Hi", "answered", [Step(1, "Hi", [], 120, 30)])
    await setup.handler(FakeAgents(result)).handle(setup.queue.deliver(setup.job))
    run = await setup.run()
    assert (run.input_tokens, run.output_tokens) == (120, 30)


async def test_a_resumed_run_is_counted(setup: Setup) -> None:
    result = AgentResult("Done after all.", "answered", resumed=True)
    await setup.handler(FakeAgents(result)).handle(setup.queue.deliver(setup.job))
    assert (await setup.run()).resumes == 1


async def test_a_hand_over_sends_the_reply_and_passes_the_conversation_to_a_person(
    setup: Setup,
) -> None:
    agents = FakeAgents(AgentResult(HANDOVER_REPLY, "review_limit"))
    assert await setup.handler(agents).handle(setup.queue.deliver(setup.job)) == "answered"
    assert [m.content for m in await setup.replies()] == [HANDOVER_REPLY]
    assert (await setup.run()).status == AgentRunStatus.SUCCEEDED  # the run itself worked
    assert (await setup.conversation()).status == ConversationStatus.HUMAN_HANDLING


async def test_a_partly_answered_message_is_sent_and_passed_to_a_person(setup: Setup) -> None:
    """Step 8.2: the teams' reply goes out as written, and staff get the rest."""
    agents = FakeAgents(
        AgentResult("Your lamp arrives tomorrow; a colleague will follow up.", "partly_answered")
    )
    assert await setup.handler(agents).handle(setup.queue.deliver(setup.job)) == "answered"
    assert [m.content for m in await setup.replies()] == [
        "Your lamp arrives tomorrow; a colleague will follow up."
    ]
    assert (await setup.conversation()).status == ConversationStatus.HUMAN_HANDLING


# --- The same job twice ----------------------------------------------------------------


async def test_a_job_delivered_again_after_it_was_done_does_nothing_twice(setup: Setup) -> None:
    agents = FakeAgents(answered())
    handler = setup.handler(agents)
    first = setup.queue.deliver(setup.job)
    again = setup.queue.deliver(setup.job, message_id="msg-2")  # e.g. sent twice

    assert await handler.handle(first) == "answered"
    assert await handler.handle(again) == "already_done"
    assert len(agents.calls) == 1  # the agents ran once
    assert len(await setup.replies()) == 1  # one reply
    assert setup.queue.deleted == [first.receipt_handle, again.receipt_handle]


async def test_two_workers_finishing_the_same_run_post_one_reply(setup: Setup) -> None:
    """The last line of defence: both claimed (one thought the other dead) and both
    finished. The unique reply per run refuses the second save."""
    handler = setup.handler(FakeAgents())
    first = await handler.save(setup.job.tenant_id, setup.job.agent_run_id, answered("A"))
    second = await handler.save(setup.job.tenant_id, setup.job.agent_run_id, answered("B"))
    assert first[0] == "answered" and first[1] is not None  # the reply's id
    assert second == ("already_done", None)
    assert [m.content for m in await setup.replies()] == ["A"]


async def test_a_run_another_worker_is_on_is_left_alone(setup: Setup) -> None:
    async with setup.tenants.session_for(setup.tenants.a) as s:
        run = await s.get_one(AgentRun, setup.job.agent_run_id)
        run.status, run.started_at = AgentRunStatus.RUNNING, func.now()
        await s.commit()
    agents = FakeAgents(answered())
    assert await setup.handler(agents).handle(setup.queue.deliver(setup.job)) == "busy"
    assert agents.calls == []
    assert setup.queue.deleted == []  # it comes back later, when the run may be finished


async def test_an_abandoned_run_is_claimed_again(setup: Setup) -> None:
    """A worker died mid-run: SQS delivers the job again after the visibility timeout, and
    the run, still "running" since long ago, is taken over."""
    async with setup.tenants.session_for(setup.tenants.a) as s:
        run = await s.get_one(AgentRun, setup.job.agent_run_id)
        run.status = AgentRunStatus.RUNNING
        run.started_at = datetime.now(UTC) - timedelta(seconds=301)
        await s.commit()
    agents = FakeAgents(answered())
    assert await setup.handler(agents).handle(setup.queue.deliver(setup.job)) == "answered"
    assert len(agents.calls) == 1


# --- Failures and the dead-letter queue --------------------------------------------------


async def test_a_failure_leaves_the_job_for_another_try(setup: Setup) -> None:
    agents = FakeAgents(TimeoutError("OpenAI is slow"))
    assert await setup.handler(agents).handle(setup.queue.deliver(setup.job)) == "will_retry"
    run = await setup.run()
    assert (run.status, run.error) == (AgentRunStatus.QUEUED, "TimeoutError: OpenAI is slow")
    assert setup.queue.deleted == []  # SQS delivers it again after the visibility timeout


async def test_the_retry_after_a_failure_answers(setup: Setup) -> None:
    agents = FakeAgents(TimeoutError("slow"), answered())
    handler = setup.handler(agents)
    assert await handler.handle(setup.queue.deliver(setup.job)) == "will_retry"
    assert await handler.handle(setup.queue.deliver(setup.job)) == "answered"
    run = await setup.run()
    assert (run.status, run.error) == (AgentRunStatus.SUCCEEDED, None)


async def test_failing_on_the_last_receive_marks_the_run_failed(setup: Setup) -> None:
    agents = FakeAgents(*(RuntimeError(f"boom {n}") for n in (1, 2, 3)))
    handler = setup.handler(agents, max_receives=3)
    outcomes = [await handler.handle(setup.queue.deliver(setup.job)) for _ in range(3)]

    assert outcomes == ["will_retry", "will_retry", "failed"]
    run = await setup.run()
    assert (run.status, run.error) == (AgentRunStatus.FAILED, "RuntimeError: boom 3")
    assert run.finished_at is not None
    assert setup.queue.deleted == []  # never deleted: SQS moves it to the DLQ
    # No reply is coming, so a person has to answer.
    assert (await setup.conversation()).status == ConversationStatus.HUMAN_HANDLING
    assert await setup.replies() == []


async def test_a_long_error_is_cut_short(setup: Setup) -> None:
    await setup.handler(FakeAgents(ValueError("x" * 5000))).handle(setup.queue.deliver(setup.job))
    assert len((await setup.run()).error or "") == 2000


# --- Jobs that can't be done -------------------------------------------------------------


async def test_a_message_that_is_not_a_job_is_left_for_the_dlq(setup: Setup) -> None:
    agents = FakeAgents()
    received = setup.queue.deliver("not json at all")
    assert await setup.handler(agents).handle(received) == "malformed"
    assert setup.queue.deleted == []


async def test_a_job_naming_another_tenants_run_touches_nothing(setup: Setup) -> None:
    other = Job(setup.job.agent_run_id, setup.tenants.b.tenant.id)  # shop-b, shop-a's run
    agents = FakeAgents(answered())
    assert await setup.handler(agents).handle(setup.queue.deliver(other)) == "already_done"
    assert agents.calls == []
    assert (await setup.run()).status == AgentRunStatus.QUEUED


async def test_a_job_for_a_run_that_does_not_exist_is_deleted(setup: Setup) -> None:
    missing = Job(uuid.uuid4(), setup.job.tenant_id)
    received = setup.queue.deliver(missing)
    assert await setup.handler(FakeAgents()).handle(received) == "already_done"
    assert setup.queue.deleted == [received.receipt_handle]


def test_job_bodies_round_trip_and_bad_ones_are_none() -> None:
    job = Job(uuid.uuid4(), uuid.uuid4())
    assert Job.from_body(job.to_body()) == job
    for bad in ["", "[]", "{}", '{"agent_run_id": "x", "tenant_id": "y"}', "null"]:
        assert Job.from_body(bad) is None


# --- Live updates (Step 5.3) --------------------------------------------------------------------

STEPS = (("main", "triage"), ("orders", "manager"), ("main", "supervisor"))


async def test_an_answered_run_publishes_its_progress_then_the_reply(setup: Setup) -> None:
    events = RecordingEvents()
    agents = FakeAgents(answered(), steps=STEPS)
    await setup.handler(agents, events=events).handle(setup.queue.deliver(setup.job))

    assert events.summary() == [
        "run started",
        "step main/triage",
        "step orders/manager",
        "step main/supervisor",
        "reply",
        "run answered",
    ]
    a = setup.tenants.a
    assert {(t, c) for t, c, _ in events.published} == {(a.tenant.id, a.conversation.id)}
    assert {getattr(e, "run_id", None) for _, _, e in events.published} == {setup.job.agent_run_id}
    reply = events.published[-2][2]
    [saved] = await setup.replies()
    assert isinstance(reply, ReplyEvent)
    assert (reply.message_id, reply.content) == (saved.id, "It arrives tomorrow.")


async def test_a_hand_over_and_a_resume_show_in_the_last_event(setup: Setup) -> None:
    events = RecordingEvents()
    result = AgentResult(HANDOVER_REPLY, "step_limit", resumed=True)
    await setup.handler(FakeAgents(result), events=events).handle(setup.queue.deliver(setup.job))
    assert events.summary() == ["run started", "reply", "run handed_over (resumed)"]


async def test_failures_publish_will_retry_then_failed(setup: Setup) -> None:
    events = RecordingEvents()
    agents = FakeAgents(RuntimeError("store down"), RuntimeError("store down"))
    handler = setup.handler(agents, max_receives=2, events=events)
    await handler.handle(setup.queue.deliver(setup.job))
    await handler.handle(setup.queue.deliver(setup.job))
    assert events.summary() == ["run started", "run will_retry", "run started", "run failed"]


async def test_a_job_for_a_finished_run_publishes_nothing(setup: Setup) -> None:
    events = RecordingEvents()
    handler = setup.handler(FakeAgents(answered()), events=events)
    await handler.handle(setup.queue.deliver(setup.job))
    published = len(events.published)
    assert await handler.handle(setup.queue.deliver(setup.job)) == "already_done"
    assert len(events.published) == published


async def test_a_worker_that_lost_the_save_announces_nothing(setup: Setup) -> None:
    """Another worker saved the reply first (and announced it): no second reply event."""
    events = RecordingEvents()
    handler = setup.handler(FakeAgents(answered("B")), events=events)
    await handler.save(setup.job.tenant_id, setup.job.agent_run_id, answered("A"))
    async with setup.tenants.session_for(setup.tenants.a) as s:  # claimable again
        run = await s.get_one(AgentRun, setup.job.agent_run_id)
        run.status = AgentRunStatus.QUEUED
        await s.commit()
    await handler.handle(setup.queue.deliver(setup.job))
    assert events.summary() == ["run started"]


# --- The policy engine (Step 6.1) ---------------------------------------------------------


async def add_rules(
    tenants: TwoTenants, data: TenantData, rules: dict[str, Any], version: int = 1
) -> None:
    async with tenants.session_for(data) as s:
        s.add(TenantPolicy(rules=rules, version=version))
        await s.commit()


def refund_call(decision: PolicyDecision, rule: str, status: str) -> ToolCallRecord:
    now = datetime.now(UTC)
    return ToolCallRecord(
        agent="billing.refund_desk",
        tool="issue_refund",
        arguments={"order_number": "ORD-10001", "amount_rupees": "2500", "amount_paise": 250000},
        decision=decision,
        rule=rule,
        status=status,
        result={"error": "needs_approval"},
        started_at=now,
        finished_at=now,
    )


async def test_the_run_gets_its_tenants_rules_and_its_id_as_refund_key(setup: Setup) -> None:
    await add_rules(setup.tenants, setup.tenants.a, DEFAULT_RULES.model_dump(), version=3)
    strict = DEFAULT_RULES.model_copy(update={"refund_auto_limit_paise": 1})
    await add_rules(setup.tenants, setup.tenants.b, strict.model_dump())  # not a's
    agents = FakeAgents(answered())
    await setup.handler(agents).handle(setup.queue.deliver(setup.job))
    [policy] = agents.policies
    assert policy.rules == DEFAULT_RULES
    assert policy.run_key == str(setup.job.agent_run_id)


@pytest.mark.parametrize("rules", [None, {"tools_by_agent": {}, "refund_limit": 5}])
async def test_missing_or_invalid_rules_deny_everything(
    setup: Setup, rules: dict[str, Any] | None
) -> None:
    if rules is not None:
        await add_rules(setup.tenants, setup.tenants.a, rules)
    agents = FakeAgents(answered())
    assert await setup.handler(agents).handle(setup.queue.deliver(setup.job)) == "answered"
    assert agents.policies[0].rules == NO_RULES


async def test_each_decision_is_recorded_with_its_rule_and_version(setup: Setup) -> None:
    await add_rules(setup.tenants, setup.tenants.a, DEFAULT_RULES.model_dump(), version=2)
    call = refund_call(PolicyDecision.NEEDS_APPROVAL, "over_refund_limit", "rejected")
    agents = FakeAgents(answered(), tool_calls=(call,))
    await setup.handler(agents).handle(setup.queue.deliver(setup.job))

    async with setup.tenants.session_for(setup.tenants.a) as s:
        [row] = (await s.scalars(select(ToolCall))).all()
    assert row.agent_run_id == setup.job.agent_run_id
    assert (row.agent_name, row.tool_name) == ("billing.refund_desk", "issue_refund")
    assert row.policy_decision == PolicyDecision.NEEDS_APPROVAL
    assert (row.policy_rule, row.policy_version) == ("over_refund_limit", 2)
    assert row.status == ToolCallStatus.REJECTED
    assert row.arguments["amount_paise"] == 250000
    assert row.result == {"error": "needs_approval"}
    # Another tenant's session doesn't see it.
    async with setup.tenants.session_for(setup.tenants.b) as s:
        assert (await s.scalars(select(ToolCall))).all() == []


async def test_a_record_stays_even_when_the_run_fails(setup: Setup) -> None:
    call = refund_call(PolicyDecision.ALLOW, "within_refund_rules", "executed")
    agents = FakeAgents(RuntimeError("model down"), tool_calls=(call,))
    assert await setup.handler(agents).handle(setup.queue.deliver(setup.job)) == "will_retry"
    async with setup.tenants.session_for(setup.tenants.a) as s:
        [row] = (await s.scalars(select(ToolCall))).all()
    assert row.status == ToolCallStatus.EXECUTED  # the refund happened: the audit says so
    assert row.policy_version is None  # this tenant had no rules row

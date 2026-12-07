"""Saving agent state to Postgres (Step 5.2): the real checkpointer on the test database,
with scripted models. A run that is cut off continues from its last checkpoint; only the
step that was cut off runs again."""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.postgres.base import BasePostgresSaver

from support_agent.agents.hand_loop import AgentResult, ModelTurn
from support_agent.agents.manager import BillingDecision, OrdersDecision
from support_agent.agents.routed_agent import run_routed
from support_agent.api.deps import get_checkpointer
from support_agent.checkpoints import (
    STATE_TYPES,
    conninfo,
    missing_migrations,
    serializer,
    thread_id_for,
)
from support_agent.db.models import AgentRun, Tenant
from support_agent.queue import Job
from support_agent.worker.jobs import JobHandler
from tests.conftest import Staff, TwoTenants, login
from tests.fake_queue import FakeQueue
from tests.fake_store import TODAY, fake_policy, fake_tools
from tests.fake_supervisor import ScriptedSupervisor, retry
from tests.test_departments import ScriptedManager, delegate, reply
from tests.test_hand_loop import ScriptedModel, answer, wants
from tests.test_parallel import MERGE, TWO_PARTS, ManagersByForm, ModelsByInstructions
from tests.test_parallel import FixedTriage as SplitTriage
from tests.test_worker_jobs import queued_run

pytestmark = pytest.mark.anyio


class CountingTriage(SplitTriage):
    def __init__(self, *requests: Any):
        super().__init__(*requests)
        self.calls = 0

    async def classify(self, message: str) -> Any:
        self.calls += 1
        return await super().classify(message)


class FailsFirst:
    """A model whose first call raises, like an OpenAI timeout; then it plays its script."""

    def __init__(self, *turns: ModelTurn):
        self.script = ScriptedModel(*turns)
        self.calls = 0

    async def respond(self, **kwargs: Any) -> ModelTurn:
        self.calls += 1
        if self.calls == 1:
            raise TimeoutError("OpenAI timed out")
        return await self.script.respond(**kwargs)


class Scenario:
    """Billing and Orders in parallel. Billing's payments worker times out on its first
    model call; Orders replies straight away."""

    def __init__(self) -> None:
        self.triage = CountingTriage(*TWO_PARTS)
        self.billing = ScriptedManager(
            delegate(BillingDecision, "payments", "Refundable on ORD-10001?"),
            reply(BillingDecision, "Billing: ₹1,547 refundable."),
        )
        self.orders = ScriptedManager(reply(OrdersDecision, "Orders: the address can change."))
        self.payments = FailsFirst(
            wants(("get_payments", {"order_number": "ORD-10001"})), answer("₹1,547 refundable.")
        )
        self.merge = ScriptedModel(answer("Merged reply."))
        self.supervisor = ScriptedSupervisor()

    async def run(
        self, saver: AsyncPostgresSaver | None, thread_id: str | None, on_step: Any = None
    ) -> AgentResult:
        return await run_routed(
            "Refund ORD-10001, and change the address on ORD-10005.",
            triage_model=self.triage,
            manager_model=ManagersByForm(
                {BillingDecision: self.billing, OrdersDecision: self.orders}
            ),
            model=ModelsByInstructions({"payments worker": self.payments, MERGE: self.merge}),  # type: ignore[dict-item]
            supervisor_model=self.supervisor,
            tools=fake_tools(),
            policy=fake_policy(),
            max_steps=6,
            max_delegations=3,
            max_retries=2,
            min_confidence=0.7,
            today=TODAY,
            checkpointer=saver,
            thread_id=thread_id,
            on_step=on_step,
        )


def new_thread() -> str:
    return thread_id_for(uuid.uuid4(), uuid.uuid4())


# --- Resume ---------------------------------------------------------------------------


async def test_a_run_cut_off_part_way_continues_where_it_stopped(
    checkpointer: AsyncPostgresSaver,
) -> None:
    scenario, thread = Scenario(), new_thread()
    with pytest.raises(TimeoutError):
        await scenario.run(checkpointer, thread)
    # Before the crash: triage, both managers' first decisions, Orders finished.
    assert (scenario.triage.calls, len(scenario.billing.calls), len(scenario.orders.calls)) == (
        1,
        1,
        1,
    )

    result = await scenario.run(checkpointer, thread)

    assert (result.answer, result.stop_reason, result.resumed) == (
        "Merged reply.",
        "answered",
        True,
    )
    assert scenario.triage.calls == 1  # not run again
    assert len(scenario.orders.calls) == 1  # its finished branch was kept (a pending write)
    assert len(scenario.billing.calls) == 2  # its first decision was kept; only the reply is new
    assert scenario.payments.calls == 3  # the failed call again, then the call after the tool
    # The result is complete: both departments, the merge and the review.
    assert [d.name for d in result.departments] == ["billing", "orders"]
    assert [s.agent for s in result.departments[0].result.steps] == ["billing.payments"] * 2


async def test_a_finished_run_is_not_run_again(checkpointer: AsyncPostgresSaver) -> None:
    """The run ended, but the worker died before storing the result: the job comes back
    and gets the saved result, without a single model call."""
    scenario, thread = Scenario(), new_thread()
    scenario.payments.calls = 1  # no failure this time
    first = await scenario.run(checkpointer, thread)
    calls = (scenario.triage.calls, len(scenario.billing.calls), scenario.payments.calls)

    again = await scenario.run(checkpointer, thread)

    assert (again.answer, again.resumed, first.resumed) == (first.answer, True, False)
    assert (scenario.triage.calls, len(scenario.billing.calls), scenario.payments.calls) == calls


async def test_a_checkpointer_needs_a_thread_and_the_other_way_round(
    checkpointer: AsyncPostgresSaver,
) -> None:
    with pytest.raises(ValueError, match="both a checkpointer and a thread id"):
        await Scenario().run(checkpointer, None)


# --- What is saved ------------------------------------------------------------------------


async def test_every_saved_state_loads_back_as_our_own_classes(
    checkpointer: AsyncPostgresSaver, caplog: pytest.LogCaptureFixture
) -> None:
    """A full run with a worker, its tools, a supervisor retry and a merge: every
    checkpoint of every agent loads without a single class being refused (a refused class
    would come back as a plain dict and break the code that reads it)."""
    scenario, thread = Scenario(), new_thread()
    scenario.payments.calls = 1
    scenario.billing = ScriptedManager(
        delegate(BillingDecision, "payments", "Refundable on ORD-10001?"),
        reply(BillingDecision, "Billing: ₹1,000."),
        reply(BillingDecision, "Billing: ₹1,547."),
    )
    scenario.supervisor = ScriptedSupervisor(retry("billing", "₹1,000", "payments say ₹1,547"))
    scenario.merge = ScriptedModel(answer("Merged: ₹1,000."), answer("Merged: ₹1,547."))
    await scenario.run(checkpointer, thread)

    with caplog.at_level(logging.WARNING):
        saved = [t async for t in checkpointer.alist({"configurable": {"thread_id": thread}})]
    assert "Blocked deserialization" not in caplog.text
    namespaces = {t.config["configurable"]["checkpoint_ns"].split(":")[0] for t in saved}
    assert {"", "billing", "orders"} <= namespaces

    state = await checkpointer.aget_tuple({"configurable": {"thread_id": thread}})
    assert state is not None
    values = state.checkpoint["channel_values"]
    assert type(values["reviews"][0]).__name__ == "Review"
    assert type(values["department_results"][0]).__name__ == "DepartmentResult"


@dataclass
class Stranger:
    """A class that isn't on the list."""

    x: int


def test_a_class_not_on_the_list_comes_back_as_a_dict() -> None:
    """Why the list matters: loading never imports a class it doesn't name."""
    saved = serializer().dumps_typed({"ours": AgentResult("x", "answered"), "other": Stranger(1)})
    loaded = serializer().loads_typed(saved)
    assert loaded["ours"] == AgentResult("x", "answered")  # on our list: rebuilt
    assert loaded["other"] == {"x": 1}  # not on it: only its data


def test_the_state_types_are_unique_and_all_classes() -> None:
    assert len(set(STATE_TYPES)) == len(STATE_TYPES)
    assert all(isinstance(t, type) for t in STATE_TYPES)


# --- Threads, tables, connections ---------------------------------------------------------


def test_thread_ids_start_with_the_tenant() -> None:
    tenant_a, tenant_b, run = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert thread_id_for(tenant_a, run) == f"tenant:{tenant_a}:run:{run}"
    # Even the same run id under another tenant is another thread.
    assert thread_id_for(tenant_a, run) != thread_id_for(tenant_b, run)


def test_conninfo_drops_the_sqlalchemy_driver_name() -> None:
    url = "postgresql+psycopg://u:p@127.0.0.1:5434/db"
    assert conninfo(url) == "postgresql://u:p@127.0.0.1:5434/db"


async def test_the_test_database_has_every_checkpoint_migration(
    checkpointer: AsyncPostgresSaver, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await missing_migrations(checkpointer) == 0
    # A library upgrade that adds a migration is noticed.
    monkeypatch.setattr(
        BasePostgresSaver, "MIGRATIONS", [*BasePostgresSaver.MIGRATIONS, "SELECT 1"]
    )
    assert await missing_migrations(checkpointer) == 1


def test_the_migration_applies_every_migration_this_library_has() -> None:
    """If this fails after upgrading langgraph-checkpoint-postgres, add an Alembic revision
    that applies the new ones (see the checkpoint tables revision's docstring)."""
    assert len(BasePostgresSaver.MIGRATIONS) == 10


# --- The worker resumes a run -------------------------------------------------------------


async def test_the_worker_resumes_a_failed_run_on_its_next_delivery(
    two_tenants: TwoTenants, checkpointer: AsyncPostgresSaver
) -> None:
    """The ticket's checkpoint without killing anything: the first attempt dies part-way
    (an exception, where a killed worker would just stop), the job comes back, and the
    run continues instead of starting over."""
    run = await queued_run(two_tenants, two_tenants.a)
    scenario = Scenario()

    async def agents(
        question: str, tenant: Tenant, thread_id: str, on_step: Any, policy: Any
    ) -> AgentResult:
        return await scenario.run(checkpointer, thread_id)

    queue = FakeQueue()
    handler = JobHandler(queue, two_tenants.sessions, agents, 3, timedelta(seconds=150))
    job = Job(run.id, two_tenants.a.tenant.id)

    assert await handler.handle(queue.deliver(job)) == "will_retry"
    assert await handler.handle(queue.deliver(job)) == "answered"

    assert scenario.triage.calls == 1
    async with two_tenants.session_for(two_tenants.a) as s:
        saved = await s.get_one(AgentRun, run.id)
    assert (saved.status.value, saved.resumes) == ("succeeded", 1)


# --- Listing a conversation's steps ---------------------------------------------------------


@pytest.fixture
def steps_api(app: FastAPI, checkpointer: AsyncPostgresSaver) -> FastAPI:
    app.dependency_overrides[get_checkpointer] = lambda: checkpointer
    return app


async def test_staff_can_list_a_conversations_steps(
    steps_api: FastAPI, api: AsyncClient, staff: Staff, checkpointer: AsyncPostgresSaver
) -> None:
    a = staff.tenants.a
    run = await queued_run(staff.tenants, a)
    scenario = Scenario()
    scenario.payments.calls = 1
    await scenario.run(checkpointer, thread_id_for(a.tenant.id, run.id))

    r = await api.get(
        f"/conversations/{a.conversation.id}/steps", headers=await login(api, staff.viewer_a)
    )
    assert r.status_code == 200
    steps = r.json()
    assert {s["agent_run_id"] for s in steps} == {str(run.id)}
    assert steps[0] == steps[0] | {"agent": "main", "step": -1, "source": "input", "next": []}
    assert steps[1]["agent"] == "main" and steps[1]["next"] == ["triage"]
    agents = {s["agent"] for s in steps}
    assert {"main", "billing", "orders", "billing/payments"} <= agents
    assert "result" in steps[-1]["changed"]  # the last top-level step set the result
    assert [s["written_at"] for s in steps] == sorted(s["written_at"] for s in steps)


async def test_another_tenants_conversation_steps_are_404(
    steps_api: FastAPI, api: AsyncClient, staff: Staff
) -> None:
    b = staff.tenants.b
    r = await api.get(
        f"/conversations/{b.conversation.id}/steps", headers=await login(api, staff.admin_a)
    )
    assert (r.status_code, r.json()["error"]["code"]) == (404, "conversation_not_found")


async def test_a_conversation_without_runs_has_no_steps(
    steps_api: FastAPI, api: AsyncClient, staff: Staff
) -> None:
    a = staff.tenants.a
    r = await api.get(
        f"/conversations/{a.conversation.id}/steps", headers=await login(api, staff.agent_a)
    )
    assert r.json() == []

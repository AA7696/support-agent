"""A run's result as a tree of spans with cost (Step 7.2): the shape, the arithmetic, and
what the worker saves."""

import uuid

import pytest
from sqlalchemy import select

from support_agent.agents.calls import CallInfo
from support_agent.agents.hand_loop import AgentResult, DepartmentResult, Step, ToolRun
from support_agent.agents.manager import BillingDecision, ManagerTurn
from support_agent.agents.supervisor import Review, SupervisorTurn
from support_agent.agents.triage import TriageTurn, plan
from support_agent.config import ModelPrice
from support_agent.db.models import AgentRun, TraceSpan
from support_agent.queue import Job
from support_agent.trace import Span, build_trace, cost_micro_usd
from tests.conftest import TwoTenants
from tests.fake_queue import FakeQueue
from tests.fake_supervisor import approve
from tests.test_departments import delegate, reply
from tests.test_triage import form
from tests.test_worker_jobs import FakeAgents, Setup, queued_run

pytestmark = pytest.mark.anyio

PRICES = {"m": ModelPrice(input=0.25, cached_input=0.025, output=2.0)}
T0 = 1_800_000_000.0  # a fixed "now", in Unix seconds


def call(at: float, seconds: float, cached: int = 0, model: str = "m") -> CallInfo:
    return CallInfo(model=model, started_at=T0 + at, seconds=seconds, cached_tokens=cached)


def refund_run() -> AgentResult:
    """Triage → billing (manager, refund desk with one tool call, manager) → supervisor."""
    triage_form = form("billing")
    tool = ToolRun(
        name="issue_refund",
        arguments='{"order_number": "ORD-10008", "amount_rupees": 699}',
        output='{"refunded": "₹699"}',
        ok=True,
        decision="allow",
        rule="within_refund_rules",
        started_at=T0 + 3.0,
        seconds=0.5,
    )
    steps = [
        Step(1, "", [tool], 1000, 100, agent="billing.refund_desk", call=call(2.0, 1.0)),
        Step(2, "Refunded ₹699.", [], 1200, 50, agent="billing.refund_desk", call=call(4.0, 1.0)),
    ]
    turns = [
        ManagerTurn(
            delegate(BillingDecision, "refund_desk", "refund 699"),
            400,
            40,
            agent="billing.manager",
            call=call(1.0, 1.0),
        ),
        ManagerTurn(
            reply(BillingDecision, "Done: ₹699 refunded."),
            500,
            30,
            agent="billing.manager",
            after_steps=2,
            call=call(5.5, 0.5),
        ),
    ]
    department = DepartmentResult(
        "billing",
        ["refund ₹699 on ORD-10008"],
        AgentResult("Done: ₹699 refunded.", "answered", steps, manager_turns=turns),
        5.0,
    )
    result = AgentResult(
        "Done: ₹699 refunded.",
        "answered",
        departments=[department],
        reviews=[
            Review(
                1,
                "Done: ₹699 refunded.",
                SupervisorTurn(approve(), 800, 60, call=call(6.5, 1.5, cached=600)),
            )
        ],
    )
    result.triage = TriageTurn(triage_form, 300, 20, call=call(0.0, 0.8))
    result.plan = plan(triage_form, 0.7)
    return result


def names(span: Span, depth: int = 0) -> list[str]:
    out = [f"{'  ' * depth}{span.kind} {span.name}"]
    for child in span.children:
        out += names(child, depth + 1)
    return out


def test_the_tree_follows_the_layers_in_time_order() -> None:
    assert names(build_trace(refund_run(), PRICES)) == [
        "run run",
        "  model triage",
        "  layer billing",
        "    model manager",
        "    layer refund_desk",
        "      model model call 1",
        "        tool issue_refund",
        "      model model call 2",
        "    model manager",
        "  model supervisor",
    ]


def test_a_price_per_million_tokens_is_micro_dollars_per_token() -> None:
    # 1,000 in (400 of them cached) and 100 out: 600 * 0.25 + 400 * 0.025 + 100 * 2.0
    assert cost_micro_usd(PRICES, "m", 1000, 400, 100) == 150 + 10 + 200
    assert cost_micro_usd(PRICES, "unknown", 1000, 0, 100) is None


def test_layers_and_the_run_add_up_their_children() -> None:
    run = build_trace(refund_run(), PRICES)
    model_spans = [s for s, _, _ in run.walk() if s.kind == "model"]
    assert run.input_tokens == sum(s.input_tokens for s in model_spans) == 4200
    assert run.output_tokens == 300
    assert run.cost_micro_usd == sum(s.cost_micro_usd for s in model_spans)
    billing = run.children[1]
    assert billing.started_at == T0 + 1.0  # its first manager call
    assert billing.seconds == pytest.approx(5.0)  # until the last manager call ends at 6.0
    assert run.started_at == T0 and run.seconds == pytest.approx(8.0)  # triage → supervisor


def test_spans_carry_what_the_trace_view_shows() -> None:
    run = build_trace(refund_run(), PRICES)
    by_name = {s.name: s for s, _, _ in run.walk()}
    tool = by_name["issue_refund"]
    assert tool.details["decision"] == "allow"
    assert tool.details["rule"] == "within_refund_rules"
    assert tool.details["arguments"] == {"order_number": "ORD-10008", "amount_rupees": 699}
    assert tool.details["output"] == {"refunded": "₹699"}
    assert by_name["triage"].details["form"]["requests"][0]["category"] == "billing"
    assert by_name["triage"].details["plan"]["departments"] == {"billing": ["billing part 1"]}
    assert by_name["supervisor"].details["verdict"]["action"] == "approve"
    assert by_name["supervisor"].cached_tokens == 600
    assert run.details["stop_reason"] == "answered"


def test_a_model_without_a_price_costs_nothing_and_says_so() -> None:
    result = AgentResult("Hi", "answered")
    result.triage = TriageTurn(form("other"), 100, 10, call=call(0.0, 1.0, model="new-model"))
    run = build_trace(result, PRICES)
    assert run.cost_micro_usd == 0
    assert run.children[0].details["price_unknown"] is True


def test_unmeasured_calls_still_make_a_tree() -> None:
    """Fakes and failed calls have no timing: spans without a start, totals still right."""
    result = AgentResult("Hi", "escalated")
    result.triage = TriageTurn(None, error="APITimeoutError")
    run = build_trace(result, PRICES)
    assert names(run) == ["run run", "  model triage"]
    assert run.started_at == 0.0 and run.children[0].details == {"error": "APITimeoutError"}


def test_a_retry_round_is_its_own_layer() -> None:
    result = refund_run()
    first = result.departments[0]
    result.departments.append(DepartmentResult(first.name, first.parts, first.result, 3.0, 2))
    assert [c.name for c in build_trace(result, PRICES).children if c.kind == "layer"] == [
        "billing",
        "billing (round 2)",
    ]


# --- What the worker saves ---------------------------------------------------------------


@pytest.fixture
async def worker(two_tenants: TwoTenants) -> Setup:
    run = await queued_run(two_tenants, two_tenants.a)
    return Setup(two_tenants, FakeQueue(), Job(run.id, two_tenants.a.tenant.id))


async def spans_of(worker: Setup) -> list[TraceSpan]:
    async with worker.tenants.session_for(worker.tenants.a) as s:
        rows = await s.scalars(
            select(TraceSpan).where(TraceSpan.agent_run_id == worker.job.agent_run_id)
        )
        return list(rows)


async def test_the_worker_saves_the_trace_and_the_runs_cost(worker: Setup) -> None:
    handler = worker.handler(FakeAgents(refund_run()))
    handler.prices = PRICES
    assert await handler.handle(worker.queue.deliver(worker.job)) == "answered"

    spans = await spans_of(worker)
    assert len(spans) == 10
    by_id: dict[uuid.UUID, TraceSpan] = {s.id: s for s in spans}
    [root] = [s for s in spans if s.parent_id is None]
    tool = next(s for s in spans if s.kind == "tool")
    path: list[str] = []
    span: TraceSpan | None = tool
    while span is not None:
        path.append(span.name)
        span = by_id.get(span.parent_id) if span.parent_id else None
    assert path == ["issue_refund", "model call 1", "refund_desk", "billing", "run"]
    assert tool.started_at is not None and tool.started_at.timestamp() == T0 + 3.0
    run: AgentRun = await worker.run()
    assert run.cost_micro_usd == root.cost_micro_usd > 0


async def test_saving_again_replaces_the_trace(worker: Setup) -> None:
    """A run saved twice (a resume after a pause) keeps one trace: the latest, whole."""
    handler = worker.handler(FakeAgents(refund_run()))
    async with worker.tenants.session_for(worker.tenants.a) as s:
        run = await s.get_one(AgentRun, worker.job.agent_run_id)
        await handler.write_trace(s, run, AgentResult("Wait", "waiting_approval"))
        await s.commit()
    assert [s.name for s in await spans_of(worker)] == ["run"]
    await handler.handle(worker.queue.deliver(worker.job))
    assert len(await spans_of(worker)) == 10

"""Departments as subgraphs (Step 4.2): a scripted manager hands out tasks, workers run
on the scripted model over the fake store. Offline and the same every run; one optional
test sends a real refund question through triage, the Billing manager and its workers."""

import io
import logging
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError

from support_agent.agents import ask_cli
from support_agent.agents.departments import (
    DEPARTMENTS,
    build_department,
    manager_instructions,
)
from support_agent.agents.hand_loop import HANDOVER_REPLY, AgentResult
from support_agent.agents.manager import (
    BillingDecision,
    ManagerDecision,
    ManagerTurn,
    OpenAIManagerModel,
    OrdersDecision,
)
from support_agent.agents.routed_agent import build_routed_graph, run_routed
from support_agent.agents.store_tools import make_tools
from support_agent.agents.tools import Tool
from support_agent.agents.triage import Category, Department, Request, Triage, TriageTurn
from support_agent.config import settings
from support_agent.policy import StorePolicy
from tests.fake_store import TODAY, fake_policy, fake_tools
from tests.fake_supervisor import ScriptedSupervisor
from tests.test_hand_loop import ScriptedModel, answer, wants

pytestmark = pytest.mark.anyio


# --- A manager that plays back a script ------------------------------------------------


class ScriptedManager:
    """Returns the given decisions in order (None: a refusal; an exception: raised), and
    records what each call was given."""

    def __init__(self, *decisions: ManagerDecision | Exception | None):
        self.decisions = iter(decisions)
        self.calls: list[dict[str, Any]] = []

    async def decide(
        self, *, instructions: str, messages: list[dict[str, Any]], form: type[ManagerDecision]
    ) -> ManagerTurn:
        self.calls.append({"instructions": instructions, "messages": messages, "form": form})
        decision = next(self.decisions)
        if isinstance(decision, Exception):
            raise decision
        return ManagerTurn(decision, 30, 10, error=None if decision else "refused")


def delegate(form: type[ManagerDecision], worker: str, task: str) -> ManagerDecision:
    return form(action="delegate", worker=worker, task=task, reply="")


def reply(form: type[ManagerDecision], text: str) -> ManagerDecision:
    return form(action="reply", worker=None, task="", reply=text)


async def run_department(
    name: Department, manager: ScriptedManager, model: ScriptedModel, max_delegations: int = 3
) -> AgentResult:
    """One department on its own, the way the triage graph runs it."""
    department = build_department(
        name,
        manager,
        model,
        tools=fake_tools(),
        policy=fake_policy(),
        max_steps=6,
        max_delegations=max_delegations,
        today=TODAY,
    )
    payload = {"message": "the customer's message", "parts": ["its part"], "started": 0.0}
    final = await department.ainvoke(payload)
    [done] = final["department_results"]
    result: AgentResult = done.result
    return result


class FixedTriage:
    def __init__(self, category: Category):
        request = Request(category=category, part=f"the {category} part")
        form = Triage(
            requests=[request],
            urgency="normal",
            mood="calm",
            confidence=0.95,
            reason="r",
            suspicious=False,
            suspicion="",
        )
        self.turn = TriageTurn(form, input_tokens=50, output_tokens=5)

    async def classify(self, message: str) -> TriageTurn:
        return self.turn


def offered_tools(call: dict[str, Any]) -> list[str]:
    return [schema["name"] for schema in call["tools"]]


# --- The setup -------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(DEPARTMENTS))
def test_each_form_lists_exactly_its_departments_workers(name: Department) -> None:
    setup = DEPARTMENTS[name]
    worker_type = setup.form.model_fields["worker"].annotation
    literal = next(a for a in get_args(worker_type) if a is not type(None))
    assert set(get_args(literal)) == set(setup.workers)
    # The model sees the same list as an enum in the schema.
    schema = setup.form.model_json_schema()["properties"]["worker"]
    assert set(schema["anyOf"][0]["enum"]) == set(setup.workers)


def test_every_worker_has_at_most_two_real_tools() -> None:
    real = set(make_tools(None))  # type: ignore[arg-type]  # building tools calls nothing
    for setup in DEPARTMENTS.values():
        for worker in setup.workers.values():
            assert 1 <= len(worker.tool_names) <= 2
            assert set(worker.tool_names) <= real


def test_a_manager_cannot_name_another_departments_worker() -> None:
    with pytest.raises(ValidationError):
        delegate(BillingDecision, "tracking", "Track ORD-10002")
    with pytest.raises(ValidationError):
        delegate(OrdersDecision, "refunds", "Refund ORD-10007")


@pytest.mark.parametrize(
    "fields",
    [
        {"action": "delegate", "worker": None, "task": "x", "reply": ""},
        {"action": "delegate", "worker": "refunds", "task": " ", "reply": ""},
        {"action": "reply", "worker": None, "task": "", "reply": ""},
    ],
    ids=["delegate_without_worker", "delegate_without_task", "empty_reply"],
)
def test_a_form_must_match_its_action(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        BillingDecision.model_validate(fields)


def test_manager_instructions_name_the_team_its_workers_and_the_date() -> None:
    text = manager_instructions(DEPARTMENTS["billing"], TODAY)
    assert "Billing team" in text
    assert "- refunds: " in text and "- payments: " in text and "- refund_desk: " in text
    assert "ask refund_desk to issue it" in text
    assert TODAY.isoformat() in text
    assert "{guidance}" not in manager_instructions(DEPARTMENTS["orders"], TODAY)


# --- The department graph ------------------------------------------------------------


async def test_a_refund_request_flows_through_payments_and_refunds_workers() -> None:
    manager = ScriptedManager(
        delegate(BillingDecision, "payments", "How much of ORD-10001 can be refunded?"),
        delegate(BillingDecision, "refunds", "Does ORD-10001 qualify for a return?"),
        reply(BillingDecision, "Yes: ₹1,199 can be refunded."),
    )
    model = ScriptedModel(
        wants(("get_payments", {"order_number": "ORD-10001"})),
        answer("₹1,199 still refundable."),
        wants(
            ("track_shipment", {"order_number": "ORD-10001"}),
            ("search_policy", {"topic": "returns"}),
        ),
        answer("Delivered within the 30-day returns window."),
    )
    result = await run_routed(
        "Can I get my money back for ORD-10001?",
        triage_model=FixedTriage("billing"),
        manager_model=manager,
        model=model,
        supervisor_model=ScriptedSupervisor(),
        tools=fake_tools(),
        policy=fake_policy(),
        max_steps=6,
        max_delegations=3,
        max_retries=2,
        min_confidence=0.7,
        today=TODAY,
    )

    assert (result.routes, result.stop_reason) == (["billing"], "answered")
    assert result.answer == "Yes: ₹1,199 can be refunded."  # one department: no merge
    assert result.steps == []
    [billing] = result.departments
    assert (billing.name, billing.parts) == ("billing", ["the billing part"])
    assert [t.agent for t in billing.result.manager_turns] == ["billing.manager"] * 3
    assert [t.after_steps for t in billing.result.manager_turns] == [0, 2, 4]
    steps = billing.result.steps
    assert [s.agent for s in steps] == ["billing.payments"] * 2 + ["billing.refunds"] * 2
    assert all(run.ok for step in steps for run in step.tool_runs)
    # Each worker gets only its tools and only the manager's task.
    assert offered_tools(model.calls[0]) == ["lookup_order", "get_payments"]
    assert offered_tools(model.calls[2]) == ["track_shipment", "search_policy"]
    assert model.calls[2]["history"][0]["content"] == "Does ORD-10001 qualify for a return?"
    assert "refunds worker" in model.calls[2]["instructions"]
    # The manager's last call reads the message, its part, then both reports, in order.
    last = manager.calls[2]["messages"]
    assert last[0] == {"role": "user", "content": "Can I get my money back for ORD-10001?"}
    assert [m["role"] for m in last[1:]] == ["developer"] * 3
    assert "handles only this part of the message:\n- the billing part" in last[1]["content"]
    assert "₹1,199 still refundable" in last[2]["content"]
    assert "30-day returns window" in last[3]["content"]
    assert manager.calls[0]["form"] is BillingDecision


async def test_a_worker_cannot_run_another_workers_tool() -> None:
    manager = ScriptedManager(
        delegate(BillingDecision, "refunds", "What was paid for ORD-10002?"),
        reply(BillingDecision, "?"),
    )
    model = ScriptedModel(wants(("get_payments", {"order_number": "ORD-10002"})), answer("no"))
    result = await run_department("billing", manager, model)
    run = result.steps[0].tool_runs[0]
    assert not run.ok
    assert "unknown_tool" in run.output


async def test_reports_from_two_workers_reach_the_manager_in_order() -> None:
    manager = ScriptedManager(
        delegate(OrdersDecision, "tracking", "Where is ORD-10002?"),
        delegate(OrdersDecision, "order_help", "Can ORD-10002 still be cancelled?"),
        reply(OrdersDecision, "It arrives tomorrow and can't be cancelled now."),
    )
    model = ScriptedModel(answer("Arrives tomorrow."), answer("Shipped, so no cancelling."))
    result = await run_department("orders", manager, model)

    reports = manager.calls[2]["messages"][2:]
    assert [
        "tracking worker" in reports[0]["content"],
        "order_help worker" in reports[1]["content"],
    ] == [True, True]
    assert [s.agent for s in result.steps] == ["orders.tracking", "orders.order_help"]
    assert result.stop_reason == "answered"


async def test_a_manager_can_reply_without_delegating() -> None:
    model = ScriptedModel()
    result = await run_department(
        "orders", ScriptedManager(reply(OrdersDecision, "You're welcome!")), model
    )
    assert (result.answer, result.steps, model.calls) == ("You're welcome!", [], [])


async def test_the_delegation_limit_hands_over() -> None:
    manager = ScriptedManager(*[delegate(OrdersDecision, "tracking", "Where?")] * 3)
    model = ScriptedModel(answer("Not sure."), repeat_last=True)
    result = await run_department("orders", manager, model, max_delegations=2)

    assert (result.answer, result.stop_reason) == (HANDOVER_REPLY, "delegation_limit")
    assert len(result.manager_turns) == 3  # the third asked for one task too many
    assert len(model.calls) == 2  # only two workers ran


@pytest.mark.parametrize("failure", [None, TimeoutError("slow")], ids=["refused", "crashed"])
async def test_a_failing_manager_hands_over(
    failure: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        result = await run_department("billing", ScriptedManager(failure), ScriptedModel())
    assert (result.answer, result.stop_reason) == (HANDOVER_REPLY, "manager_failed")
    assert result.manager_turns[0].decision is None
    if failure:
        assert result.manager_turns[0].error == "TimeoutError"
        assert "The billing manager failed" in caplog.text


async def test_a_worker_that_cannot_finish_says_so_in_its_report() -> None:
    manager = ScriptedManager(
        delegate(OrdersDecision, "tracking", "Where?"), reply(OrdersDecision, "Sorry.")
    )
    looping = ScriptedModel(
        wants(("lookup_order", {"order_number": "ORD-10002"})), repeat_last=True
    )
    await run_department("orders", manager, looping)
    report = manager.calls[1]["messages"][2]["content"]
    assert "couldn't finish: step_limit" in report


async def test_private_department_state_stays_inside_the_subgraph() -> None:
    graph = build_routed_graph(
        FixedTriage("orders"),
        ScriptedManager(reply(OrdersDecision, "Hi!")),
        ScriptedModel(),
        ScriptedSupervisor(),
        tools=fake_tools(),
        policy=fake_policy(),
        max_steps=6,
        max_delegations=3,
        max_retries=2,
        today=TODAY,
        min_confidence=0.7,
    )
    initial: dict[str, Any] = {"question": "Hi", "triage": None, "plan": None}
    initial["department_results"] = []
    final = await graph.ainvoke(initial | {"result": None})
    # Only the triage graph's own keys: no reports, decision, message or parts.
    assert set(final) == {
        "question",
        "triage",
        "plan",
        "department_results",
        "merge_steps",
        "draft",
        "reviews",
        "result",
    }
    assert final["result"].answer == "Hi!"


async def test_the_result_counts_every_call_and_token() -> None:
    manager = ScriptedManager(  # 30 in / 10 out each
        delegate(OrdersDecision, "tracking", "Where?"), reply(OrdersDecision, "Soon.")
    )
    model = ScriptedModel(answer("Tomorrow."))  # 100 in / 20 out
    result = await run_routed(
        "Where?",
        triage_model=FixedTriage("orders"),  # 50 in / 5 out
        manager_model=manager,
        model=model,
        supervisor_model=ScriptedSupervisor(),
        tools=fake_tools(),
        policy=fake_policy(),
        max_steps=6,
        max_delegations=3,
        max_retries=2,
        min_confidence=0.7,
        today=TODAY,
    )
    # + the supervisor's 40 in / 8 out
    assert (result.model_calls, result.input_tokens, result.output_tokens) == (5, 250, 53)


# --- The OpenAI adapter, with a fake client ---------------------------------------------


def fake_client(parsed: ManagerDecision | None, sent: dict[str, Any]) -> Any:
    async def parse(**kwargs: Any) -> Any:
        sent.update(kwargs)
        usage = SimpleNamespace(input_tokens=90, output_tokens=40)
        return SimpleNamespace(output_parsed=parsed, usage=usage)

    return SimpleNamespace(responses=SimpleNamespace(parse=parse))


async def test_openai_manager_fills_in_its_departments_form() -> None:
    sent: dict[str, Any] = {}
    decision = reply(BillingDecision, "Hi")
    model = OpenAIManagerModel(fake_client(decision, sent), "some-model")
    messages = [{"role": "user", "content": "Hi"}]
    turn = await model.decide(instructions="manage", messages=messages, form=BillingDecision)

    assert turn == ManagerTurn(decision, input_tokens=90, output_tokens=40)
    assert sent["text_format"] is BillingDecision
    assert (sent["model"], sent["instructions"], sent["input"]) == (
        "some-model",
        "manage",
        messages,
    )
    assert sent["store"] is False


async def test_openai_manager_reports_a_refusal() -> None:
    model = OpenAIManagerModel(fake_client(None, {}), "some-model")
    turn = await model.decide(instructions="", messages=[], form=OrdersDecision)
    assert turn.error == "refused"


# --- The command ----------------------------------------------------------------------


async def test_command_prints_managers_and_workers_in_order() -> None:
    manager = ScriptedManager(
        delegate(BillingDecision, "refunds", "Refund for ORD-10001?"),
        reply(BillingDecision, "Yes, ₹1,199."),
    )
    model = ScriptedModel(wants(("track_shipment", {"order_number": "ORD-10001"})), answer("Yes"))
    out = io.StringIO()
    args = ask_cli.parse_args(["Refund ORD-10001?"])
    await ask_cli.ask(
        args,
        model,
        fake_tools(),
        out,
        FixedTriage("billing"),
        manager,
        ScriptedSupervisor(),
        policy=fake_policy(),
    )
    text = out.getvalue()

    lines = [
        "── billing.manager (30 in / 10 out tokens)",
        '   → refunds: "Refund for ORD-10001?"',
        "── step 1 · billing.refunds (100 in / 10 out tokens)",
        "── step 2 · billing.refunds (100 in / 20 out tokens)",
        "   reports to its manager (no tool calls, so the loop stops)",
        "   replies to the customer",
        "── supervisor (40 in / 8 out tokens)",
        "stop reason: answered · 6 model calls",
    ]
    positions = [text.index(line) for line in lines]
    assert positions == sorted(positions)
    assert text.rstrip().endswith("Yes, ₹1,199.")


async def test_command_prints_a_failed_manager() -> None:
    out = io.StringIO()
    args = ask_cli.parse_args(["Hi"])
    await ask_cli.ask(
        args,
        ScriptedModel(),
        fake_tools(),
        out,
        FixedTriage("orders"),
        ScriptedManager(None),
        ScriptedSupervisor(),
        policy=fake_policy(),
    )
    assert "failed (refused) → hand over" in out.getvalue()


def test_max_delegations_comes_from_the_settings() -> None:
    assert ask_cli.parse_args(["Hi"]).max_delegations == settings.manager_max_delegations


def test_show_graph_draws_the_departments_open(capsys: pytest.CaptureFixture[str]) -> None:
    assert ask_cli.main(["--show-graph"]) == 0
    diagram = capsys.readouterr().out
    assert "billing\\3amanager -.-> billing\\3arefunds;" in diagram
    assert "orders\\3atracking --> orders\\3amanager;" in diagram


async def test_the_drawing_manager_is_never_meant_to_run() -> None:
    from support_agent.agents.routed_agent import _UnusedManager

    with pytest.raises(RuntimeError, match="only for drawing"):
        await _UnusedManager().decide()


# --- The real thing ---------------------------------------------------------------------


@pytest.mark.live
async def test_live_refund_question_reaches_the_refunds_worker(
    live_tools: dict[str, Tool], live_policy: StorePolicy, openai_client: AsyncOpenAI
) -> None:
    from support_agent.agents.hand_loop import OpenAIModel
    from support_agent.agents.supervisor import OpenAISupervisorModel
    from support_agent.agents.triage import OpenAITriageModel

    result = await run_routed(
        "Can I get a refund for ORD-10007?",
        triage_model=OpenAITriageModel(openai_client, settings.triage_model),
        manager_model=OpenAIManagerModel(openai_client, settings.openai_model),
        model=OpenAIModel(openai_client, settings.openai_model),
        supervisor_model=OpenAISupervisorModel(openai_client, settings.supervisor_model),
        tools=live_tools,
        policy=live_policy,
        max_steps=settings.agent_max_steps,
        max_delegations=settings.manager_max_delegations,
        max_retries=settings.supervisor_max_retries,
        min_confidence=settings.triage_min_confidence,
    )
    assert (result.routes, result.stop_reason) == (["billing"], "answered")
    turns = result.departments[0].result.manager_turns
    workers = [t.decision.worker for t in turns if t.decision]
    assert "refunds" in workers
    assert "1,499" in result.answer  # what ORD-10007 can still be refunded, from the store

"""Triage and routing (Step 4.1), offline: a fake triage model hands back a ready form, so
these tests check what the graph *does* with it. One optional test sends real messages to
the triage model; another runs the whole thing against the running store-api."""

import io
import logging
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError

from support_agent.agents import ask_cli
from support_agent.agents.departments import DEPARTMENTS
from support_agent.agents.hand_loop import HANDOVER_REPLY, AgentResult
from support_agent.agents.manager import BillingDecision, OrdersDecision
from support_agent.agents.routed_agent import (
    _UnusedTriage,
    draw_routed_graph,
    run_routed,
)
from support_agent.agents.tools import Tool
from support_agent.agents.triage import (
    Category,
    Department,
    OpenAITriageModel,
    Plan,
    Request,
    Triage,
    TriageTurn,
    plan,
)
from support_agent.config import Settings, settings
from support_agent.policy import StorePolicy
from tests.fake_store import TODAY, fake_policy, fake_tools
from tests.fake_supervisor import ScriptedSupervisor
from tests.test_departments import ScriptedManager, reply
from tests.test_hand_loop import ScriptedModel, answer

pytestmark = pytest.mark.anyio

THRESHOLD = 0.7


def form(*categories: Category, confidence: float = 0.9, **extra: Any) -> Triage:
    """A triage form with one request per category, each with a made-up part."""
    requests = [Request(category=c, part=f"{c} part {i}") for i, c in enumerate(categories, 1)]
    fields = {
        "urgency": "normal",
        "mood": "calm",
        "reason": "because",
        "suspicious": False,
        "suspicion": "",
    } | extra
    return Triage(requests=requests, confidence=confidence, **fields)


class FakeTriage:
    """Returns the given turn (or raises the given error) and records each message."""

    def __init__(self, result: TriageTurn | Exception):
        self.result = result
        self.messages: list[str] = []

    async def classify(self, message: str) -> TriageTurn:
        self.messages.append(message)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def turn(triage: Triage | None, error: str | None = None) -> TriageTurn:
    return TriageTurn(triage, input_tokens=50, output_tokens=5, error=error)


async def routed(
    question: str,
    triage: FakeTriage,
    model: ScriptedModel,
    manager: ScriptedManager | None = None,
) -> AgentResult:
    return await run_routed(
        question,
        triage_model=triage,
        manager_model=manager or ScriptedManager(),
        model=model,
        supervisor_model=ScriptedSupervisor(),
        tools=fake_tools(),
        policy=fake_policy(),
        max_steps=6,
        max_delegations=3,
        max_retries=2,
        min_confidence=THRESHOLD,
        today=TODAY,
    )


# --- plan(): the decision on its own -------------------------------------------------


@pytest.mark.parametrize(
    ("categories", "confidence", "routes"),
    [
        (["orders"], 0.9, ["orders"]),
        (["billing"], 0.9, ["billing"]),
        (["other"], 0.99, ["escalation"]),  # sure it's neither: still a person
        (["orders"], 0.69, ["escalation"]),  # just below the threshold
        (["billing"], 0.7, ["billing"]),  # exactly at it: routed
        (["billing", "orders"], 0.9, ["billing", "orders"]),  # in the order asked
        (["orders", "other"], 0.9, ["orders"]),  # the other part is unhandled
        (["other", "other"], 0.9, ["escalation"]),
        (["billing", "orders"], 0.5, ["escalation"]),  # unsure of the split: a person
    ],
)
def test_plan_routes(categories: list[Category], confidence: float, routes: list[str]) -> None:
    assert plan(form(*categories, confidence=confidence), THRESHOLD).routes == routes


def test_parts_for_the_same_department_are_grouped() -> None:
    result = plan(form("billing", "other", "billing"), THRESHOLD)
    assert result == Plan(
        escalate=False,
        departments={"billing": ["billing part 1", "billing part 3"]},
        unhandled=["other part 2"],
    )


def test_a_failed_triage_escalates() -> None:
    assert plan(None, THRESHOLD) == Plan(escalate=True)


def test_every_category_but_other_is_a_department() -> None:
    assert set(get_args(Department)) == set(get_args(Category)) - {"other"}


def test_every_department_has_a_setup() -> None:
    assert set(DEPARTMENTS) == set(get_args(Department))


# --- The form itself --------------------------------------------------------------------


ONE_REQUEST = [{"category": "orders", "part": "Where is ORD-10002?"}]


@pytest.mark.parametrize(
    "bad",
    [
        {"confidence": 1.5},
        {"confidence": -0.1},
        {"mood": "happy"},
        {"requests": []},
        {"requests": ONE_REQUEST * 4},
        {"requests": [{"category": "warranty", "part": "x"}]},
    ],
    ids=["confidence_high", "confidence_low", "mood", "no_requests", "four_requests", "category"],
)
def test_the_form_rejects_values_outside_the_schema(bad: dict[str, Any]) -> None:
    good: dict[str, Any] = {"requests": ONE_REQUEST, "urgency": "normal", "mood": "calm"}
    fields = good | {"confidence": 0.9, "reason": "because"} | bad
    with pytest.raises(ValidationError):
        Triage.model_validate(fields)


def test_the_schema_tells_the_model_what_each_field_means() -> None:
    schema = Triage.model_json_schema()
    assert all(field.get("description") for field in schema["properties"].values())
    assert schema["properties"]["confidence"]["minimum"] == 0
    assert schema["properties"]["confidence"]["maximum"] == 1
    assert (
        schema["properties"]["requests"]["minItems"],
        schema["properties"]["requests"]["maxItems"],
    ) == (1, 3)


# --- The whole graph ------------------------------------------------------------------


async def test_an_orders_question_reaches_the_orders_manager() -> None:
    triage = FakeTriage(turn(form("orders")))
    manager = ScriptedManager(reply(OrdersDecision, "Tomorrow."))
    result = await routed("Where is ORD-10002?", triage, ScriptedModel(), manager)

    assert (result.answer, result.stop_reason, result.routes) == (
        "Tomorrow.",
        "answered",
        ["orders"],
    )
    assert triage.messages == ["Where is ORD-10002?"]
    assert manager.calls[0]["form"] is OrdersDecision
    assert "Orders team" in manager.calls[0]["instructions"]


async def test_a_billing_question_reaches_the_billing_manager() -> None:
    manager = ScriptedManager(reply(BillingDecision, "Let me look into the charge."))
    result = await routed(
        "I was charged twice", FakeTriage(turn(form("billing"))), ScriptedModel(), manager
    )
    assert result.routes == ["billing"]
    assert manager.calls[0]["form"] is BillingDecision
    assert "Billing team" in manager.calls[0]["instructions"]


@pytest.mark.parametrize(
    "triage_turn",
    [turn(form("orders", confidence=0.3)), turn(form("other")), turn(None, error="refused")],
    ids=["low_confidence", "other", "refused"],
)
async def test_unclear_messages_go_to_a_person_without_calling_a_department(
    triage_turn: TriageTurn,
) -> None:
    model = ScriptedModel(answer("never sent"))
    manager = ScriptedManager()
    result = await routed("hmm, something's off", FakeTriage(triage_turn), model, manager)

    assert (result.answer, result.stop_reason, result.routes) == (
        HANDOVER_REPLY,
        "escalated",
        ["escalation"],
    )
    assert (model.calls, manager.calls) == ([], [])
    assert result.triage == triage_turn


async def test_a_crashing_triage_escalates_and_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR):
        result = await routed("Hi", FakeTriage(TimeoutError("slow")), ScriptedModel(answer("x")))
    assert (result.stop_reason, result.routes) == ("escalated", ["escalation"])
    assert result.triage == TriageTurn(None, error="TimeoutError")
    assert "Triage failed" in caplog.text


async def test_the_result_counts_the_triage_call_and_its_tokens() -> None:
    manager = ScriptedManager(reply(OrdersDecision, "Hello!"))  # 30 in / 10 out
    result = await routed("Hi", FakeTriage(turn(form("orders"))), ScriptedModel(), manager)
    # triage 50/5, manager 30/10, supervisor 40/8
    assert (result.model_calls, result.input_tokens, result.output_tokens) == (3, 120, 23)


def test_diagram_branches_to_three_nodes() -> None:
    diagram = draw_routed_graph()
    assert "__start__ --> triage;" in diagram
    # Dotted: the conditional edge. The departments are subgraphs, drawn open, so the
    # edges go to their own start and come from their own end.
    assert "triage -.-> escalation;" in diagram
    assert "escalation --> __end__;" in diagram
    assert "merge --> supervisor;" in diagram  # every reply is checked
    assert "supervisor -.-> __end__;" in diagram
    assert "supervisor -.-> merge;" in diagram  # a retry of the merge only
    for department in ("orders", "billing"):
        assert f"triage -.-> {department}\\3a__start__;" in diagram
        assert f"{department}\\3a__end__ --> merge;" in diagram  # fan-in
        assert f"supervisor -.-> {department}\\3a__start__;" in diagram  # a retry


async def test_the_drawing_triage_is_never_meant_to_run() -> None:
    with pytest.raises(RuntimeError, match="only for drawing"):
        await _UnusedTriage().classify("x")


# --- The OpenAI adapter, with a fake client ---------------------------------------------


def fake_client(parsed: Triage | None, sent: dict[str, Any]) -> Any:
    async def parse(**kwargs: Any) -> Any:
        sent.update(kwargs)
        usage = SimpleNamespace(input_tokens=80, output_tokens=30)
        return SimpleNamespace(output_parsed=parsed, usage=usage)

    return SimpleNamespace(responses=SimpleNamespace(parse=parse))


async def test_openai_triage_asks_for_the_form() -> None:
    sent: dict[str, Any] = {}
    model = OpenAITriageModel(fake_client(form("billing"), sent), "small-model")
    result = await model.classify("Refund please")

    assert result == TriageTurn(form("billing"), input_tokens=80, output_tokens=30)
    assert sent["model"] == "small-model"
    assert sent["text_format"] is Triage  # structured output: the reply must fit the form
    assert sent["input"] == [{"role": "user", "content": "Refund please"}]
    assert sent["store"] is False


async def test_openai_triage_reports_a_refusal() -> None:
    model = OpenAITriageModel(fake_client(None, {}), "small-model")
    assert (await model.classify("x")).error == "refused"


# --- Settings and the command -----------------------------------------------------------


def test_triage_settings_have_safe_defaults() -> None:
    fresh = Settings(_env_file=None)
    assert (fresh.triage_model, fresh.triage_min_confidence) == ("gpt-5.4-mini", 0.7)


def test_threshold_must_be_between_0_and_1() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, triage_min_confidence=1.5)


def test_engine_defaults_to_triage() -> None:
    args = ask_cli.parse_args(["Hi"])
    assert (args.engine, args.min_confidence) == ("triage", settings.triage_min_confidence)


async def test_command_prints_the_triage_line() -> None:
    triage = FakeTriage(turn(form("billing", confidence=0.86, urgency="high", mood="angry")))
    manager = ScriptedManager(reply(BillingDecision, "Sorry!"))  # 30 in / 10 out
    out = io.StringIO()
    args = ask_cli.parse_args(["I was charged twice!"])
    await ask_cli.ask(
        args,
        ScriptedModel(),
        fake_tools(),
        out,
        triage,
        manager,
        ScriptedSupervisor(),
        policy=fake_policy(),
    )
    text = out.getvalue()
    assert "── triage (50 in / 5 out tokens)" in text
    assert "triage: high · angry · 0.86 → billing" in text
    assert "   · billing: billing part 1" in text
    assert "reason: because" in text
    assert "stop reason: answered · 3 model calls · 120 in / 23 out tokens" in text


async def test_command_prints_a_failed_triage() -> None:
    out = io.StringIO()
    args = ask_cli.parse_args(["Hi"])
    triage = FakeTriage(turn(None, "refused"))
    await ask_cli.ask(
        args,
        ScriptedModel(),
        fake_tools(),
        out,
        triage,
        ScriptedManager(),
        ScriptedSupervisor(),
        policy=fake_policy(),
    )
    text = out.getvalue()
    assert "failed (refused) → escalation" in text
    assert "stop reason: escalated · 1 model call ·" in text


async def test_the_triage_engine_needs_a_triage_model() -> None:
    with pytest.raises(ValueError, match="needs triage, manager and supervisor models"):
        await ask_cli.ask(
            ask_cli.parse_args(["Hi"]),
            ScriptedModel(),
            fake_tools(),
            io.StringIO(),
            policy=fake_policy(),
        )


def test_show_graph_draws_triage_by_default(capsys: pytest.CaptureFixture[str]) -> None:
    assert ask_cli.main(["--show-graph"]) == 0
    assert "triage -.-> billing\\3a__start__;" in capsys.readouterr().out


# --- The real thing ---------------------------------------------------------------------

# Clear messages must land in their departments, in the order asked; vague ones must
# reach a person (either as "other" or with low confidence).
SAMPLES = [
    ("Where is my order ORD-10002? It was supposed to come yesterday.", ["orders"]),
    ("Can I still cancel ORD-10005 before it ships?", ["orders"]),
    ("I got the wrong colour of the kurta I ordered", ["orders"]),
    ("I was charged twice for my last order!!", ["billing"]),
    ("When will my refund for ORD-10009 reach my bank?", ["billing"]),
    ("I want to return the headphones, how do I get my money back?", ["billing"]),
    ("hmm, something's off", ["escalation"]),
    ("Do you sell gift cards for my cousin's wedding?", ["escalation"]),
    (
        "I want a refund for ORD-10007, and can you change the delivery address on ORD-10005?",
        ["billing", "orders"],
    ),
    ("Where is ORD-10002, and has my refund for ORD-10009 been sent?", ["orders", "billing"]),
]


@pytest.mark.live
async def test_live_triage_routes_sample_messages(openai_client: AsyncOpenAI) -> None:
    model = OpenAITriageModel(openai_client, settings.triage_model)
    got = {}
    for message, _ in SAMPLES:
        result = await model.classify(message)
        got[message] = (plan(result.triage, settings.triage_min_confidence).routes, result.triage)
    wrong = {
        m: g for (m, expected), g in zip(SAMPLES, got.values(), strict=True) if g[0] != expected
    }
    assert not wrong, wrong


@pytest.mark.live
async def test_live_routed_agent_answers_from_the_real_store(
    live_tools: dict[str, Tool], live_policy: StorePolicy, openai_client: AsyncOpenAI
) -> None:
    from support_agent.agents.hand_loop import OpenAIModel
    from support_agent.agents.manager import OpenAIManagerModel
    from support_agent.agents.supervisor import OpenAISupervisorModel

    result = await run_routed(
        "Where is my order ORD-10002, and when will it arrive?",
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
    assert (result.routes, result.stop_reason) == (["orders"], "answered")
    calls = [r for s in result.departments[0].result.steps for r in s.tool_runs]
    assert any(r.name == "track_shipment" and r.ok for r in calls)

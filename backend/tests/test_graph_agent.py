"""The LangGraph agent (Step 3.2). The main promise: on the same script, it gives exactly
the same result as the hand-written loop (Step 3.1) and sends the model exactly the same
requests. The scripted fake model and its helpers come from the Step 3.1 tests."""

import dataclasses
import io
import json
import logging
from collections.abc import Callable
from typing import Any

import pytest
from langgraph.errors import GraphRecursionError
from openai import AsyncOpenAI

from support_agent.agents import ask_cli, graph_agent
from support_agent.agents.graph_agent import build_graph, draw_graph, run_agent_graph
from support_agent.agents.hand_loop import HANDOVER_REPLY, run_agent
from support_agent.agents.tools import Tool
from support_agent.config import settings
from support_agent.policy import StorePolicy
from tests.fake_store import TODAY, fake_policy, fake_tools
from tests.test_hand_loop import ScriptedModel, answer, exploding, wants

pytestmark = pytest.mark.anyio

# Each scenario builds a fresh script: (question, max_steps, model).
Scenario = Callable[[], tuple[str, int, ScriptedModel]]

SCENARIOS: dict[str, Scenario] = {
    "answer_without_tools": lambda: ("Hi!", 6, ScriptedModel(answer("Hello!"))),
    "one_tool": lambda: (
        "Where is ORD-10002?",
        6,
        ScriptedModel(wants(("lookup_order", {"order_number": "ORD-10002"})), answer("Tomorrow.")),
    ),
    "two_tools_in_one_turn_with_text": lambda: (
        "Can I return ORD-10001?",
        6,
        ScriptedModel(
            dataclasses.replace(
                wants(
                    ("lookup_order", {"order_number": "ord-10001"}),
                    ("search_policy", {"topic": "returns"}),
                ),
                text="Let me check.",
            ),
            answer("Yes, 22 days left."),
        ),
    ),
    "several_rounds": lambda: (
        "Where is ORD-10009 and can I get a refund?",
        6,
        ScriptedModel(
            wants(("lookup_order", {"order_number": "ORD-10009"})),
            wants(("search_policy", {"topic": "refunds"})),
            answer("It's lost; a colleague will arrange the refund."),
        ),
    ),
    "unknown_order": lambda: (
        "Where is ORD-99999?",
        6,
        ScriptedModel(wants(("lookup_order", {"order_number": "ORD-99999"})), answer("?")),
    ),
    "unknown_tool": lambda: (
        "Refund me",
        6,
        ScriptedModel(wants(("refund", "{}")), answer("I can't do that myself.")),
    ),
    "invalid_json": lambda: (
        "Where?",
        6,
        ScriptedModel(wants(("lookup_order", "{not json")), answer("Sorry.")),
    ),
    "not_in_enum": lambda: (
        "Warranty?",
        6,
        ScriptedModel(wants(("search_policy", {"topic": "warranty"})), answer("Sorry.")),
    ),
    "empty_reply": lambda: ("Hi", 6, ScriptedModel(answer("   "))),
    "step_limit": lambda: (
        "Loop forever",
        4,
        ScriptedModel(wants(("search_policy", {"topic": "returns"})), repeat_last=True),
    ),
    "step_limit_of_one": lambda: (
        "Loop forever",
        1,
        ScriptedModel(wants(("search_policy", {"topic": "returns"})), repeat_last=True),
    ),
    "answers_on_the_last_allowed_step": lambda: (
        "Where is ORD-10002?",
        2,
        ScriptedModel(wants(("lookup_order", {"order_number": "ORD-10002"})), answer("Soon.")),
    ),
}


@pytest.mark.parametrize("scenario", SCENARIOS.values(), ids=SCENARIOS.keys())
async def test_graph_matches_the_hand_written_loop(scenario: Scenario) -> None:
    question, max_steps, hand_model = scenario()
    _, _, graph_model = scenario()

    hand = await run_agent(
        question,
        model=hand_model,
        tools=fake_tools(),
        policy=fake_policy(),
        max_steps=max_steps,
        today=TODAY,
    )
    graph = await run_agent_graph(
        question,
        model=graph_model,
        tools=fake_tools(),
        policy=fake_policy(),
        max_steps=max_steps,
        today=TODAY,
    )

    assert graph == hand  # answer, stop reason and the whole step-by-step trace
    assert graph_model.calls == hand_model.calls  # same instructions, history and tools


async def test_a_crashing_tool_is_handled_the_same_way(caplog: pytest.LogCaptureFixture) -> None:
    model = ScriptedModel(wants(("lookup_order", {"order_number": "ORD-10002"})), answer("Sorry"))
    with caplog.at_level(logging.ERROR):
        result = await run_agent_graph(
            "Where?",
            model=model,
            tools=fake_tools(exploding),
            policy=fake_policy(),
            max_steps=6,
            today=TODAY,
        )
    output = result.steps[0].tool_runs[0].output
    assert json.loads(output) == {"error": "tool_failed", "message": "The tool failed"}
    assert "hunter2" in caplog.text


async def test_step_limit_counts_model_calls() -> None:
    model = ScriptedModel(wants(("search_policy", {"topic": "returns"})), repeat_last=True)
    result = await run_agent_graph(
        "x", model=model, tools=fake_tools(), policy=fake_policy(), max_steps=3, today=TODAY
    )
    assert (result.answer, result.stop_reason) == (HANDOVER_REPLY, "step_limit")
    assert len(model.calls) == len(result.steps) == 3


async def test_the_final_state_holds_the_whole_history() -> None:
    model = ScriptedModel(wants(("search_policy", {"topic": "shipping"})), answer("3-7 days"))
    graph = build_graph(model, tools=fake_tools(), policy=fake_policy(), max_steps=6, today=TODAY)
    final = await graph.ainvoke(
        {
            "messages": [{"role": "user", "content": "Shipping?"}],
            "steps": [],
            "model_calls": 0,
            "last_turn": None,
            "answer": "",
            "stop_reason": None,
        }
    )
    # The reducer appended each node's items: question, tool request, tool result, answer.
    kinds = [m.get("type", m.get("role")) for m in final["messages"]]
    assert kinds == ["user", "function_call", "function_call_output", "message"]
    assert final["model_calls"] == 2


async def test_recursion_limit_is_a_backstop_if_the_stop_logic_breaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pretend the step-limit rule is broken: the tools node never ends the run.
    real_build = graph_agent.build_graph

    def build_without_limit(model: Any, *, max_steps: int, **kwargs: Any) -> Any:
        return real_build(model, max_steps=10**6, **kwargs)

    monkeypatch.setattr(graph_agent, "build_graph", build_without_limit)
    model = ScriptedModel(wants(("search_policy", {"topic": "returns"})), repeat_last=True)
    with pytest.raises(GraphRecursionError):
        await run_agent_graph(
            "x", model=model, tools=fake_tools(), policy=fake_policy(), max_steps=3, today=TODAY
        )
    assert len(model.calls) == 4  # stopped by LangGraph after 2 * 3 + 2 node runs


def test_diagram_shows_the_loop() -> None:
    diagram = draw_graph()
    assert "__start__ --> agent;" in diagram
    assert "agent -.-> tools;" in diagram  # dotted: conditional edges
    assert "agent -.-> __end__;" in diagram
    assert "tools -.-> agent;" in diagram
    assert "tools -.-> __end__;" in diagram


async def test_the_drawing_model_is_never_meant_to_run() -> None:
    with pytest.raises(RuntimeError, match="only for drawing"):
        await graph_agent._UnusedModel().respond()


# --- The command ----------------------------------------------------------------------


async def test_command_can_use_the_graph_engine() -> None:
    model = ScriptedModel(
        wants(("lookup_order", {"order_number": "ORD-10002"})), answer("Your lamp arrives.")
    )
    out = io.StringIO()
    args = ask_cli.parse_args(["Where is ORD-10002?", "--engine", "graph"])
    result = await ask_cli.ask(args, model, fake_tools(), out, policy=fake_policy())
    assert result.stop_reason == "answered"
    assert "✓ lookup_order" in out.getvalue()


def test_show_graph_needs_no_question_and_no_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "openai_api_key", None)
    assert ask_cli.main(["--show-graph", "--engine", "graph"]) == 0
    assert "agent -.-> tools;" in capsys.readouterr().out


def test_a_question_is_required_without_show_graph(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        ask_cli.parse_args([])
    assert "a question is required" in capsys.readouterr().err


# --- The real thing (only with OPENAI_API_KEY) --------------------------------------------


@pytest.mark.live
async def test_live_graph_agent_answers_from_the_real_store(
    live_tools: dict[str, Tool], live_policy: StorePolicy, openai_client: AsyncOpenAI
) -> None:
    from support_agent.agents.hand_loop import OpenAIModel

    result = await run_agent_graph(
        "Where is my order ORD-10002, and when will it arrive?",
        model=OpenAIModel(openai_client, settings.openai_model),
        tools=live_tools,
        policy=live_policy,
        max_steps=settings.agent_max_steps,
    )
    assert result.stop_reason == "answered"
    calls = [r for s in result.steps for r in s.tool_runs]
    assert any(r.name == "track_shipment" and "10002" in r.arguments and r.ok for r in calls)

"""The hand-written agent loop (Step 3.1), driven by a scripted fake model and a fake
store-api: free, offline and the same every run. One optional test talks to the real
OpenAI API and the running store-api."""

import dataclasses
import io
import itertools
import json
import logging
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from openai import APIConnectionError, AsyncOpenAI
from openai.types.responses import Response
from pydantic import SecretStr

from support_agent.agents import ask_cli, store_tools
from support_agent.agents.hand_loop import (
    HANDOVER_REPLY,
    AgentResult,
    ModelTurn,
    OpenAIModel,
    Step,
    ToolRequest,
    run_agent,
)
from support_agent.agents.store_client import SecretNotFound
from support_agent.agents.tools import POLICIES, SEARCH_POLICY, PolicyTopic, SearchPolicyArgs, Tool
from support_agent.config import settings
from support_agent.policy import StorePolicy
from tests.fake_store import TODAY, fake_policy, fake_read_tools, fake_tools

pytestmark = pytest.mark.anyio


# --- A fake model that plays back a script ------------------------------------------


class ScriptedModel:
    """Returns the given turns in order (the last one forever if repeat_last), and records
    what the loop sent on every call."""

    def __init__(self, *turns: ModelTurn, repeat_last: bool = False):
        self.turns = (
            iter(itertools.chain(turns[:-1], itertools.repeat(turns[-1])))
            if repeat_last
            else iter(turns)
        )
        self.calls: list[dict[str, Any]] = []

    async def respond(
        self, *, instructions: str, history: list[Any], tools: list[dict[str, Any]]
    ) -> ModelTurn:
        self.calls.append({"instructions": instructions, "history": list(history), "tools": tools})
        return next(self.turns)


def answer(text: str) -> ModelTurn:
    return ModelTurn(
        text, [], [{"type": "message", "text": text}], input_tokens=100, output_tokens=20
    )


def wants(*calls: tuple[str, dict[str, Any] | str]) -> ModelTurn:
    """A turn asking for tools. Arguments as a dict (valid JSON) or raw text (maybe not)."""
    requests = [
        ToolRequest(f"call_{i}", name, args if isinstance(args, str) else json.dumps(args))
        for i, (name, args) in enumerate(calls, start=1)
    ]
    items = [{"type": "function_call", "call_id": r.call_id, "name": r.name} for r in requests]
    return ModelTurn("", requests, items, input_tokens=100, output_tokens=10)


def tool_outputs(history: list[Any]) -> dict[str, dict[str, Any]]:
    """The tool results in a history, by call_id, parsed back from JSON."""
    return {
        item["call_id"]: json.loads(item["output"])
        for item in history
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    }


async def run(
    model: ScriptedModel,
    question: str = "Where is ORD-10002?",
    max_steps: int = 6,
    tools: dict[str, Tool] | None = None,
) -> AgentResult:
    return await run_agent(
        question,
        model=model,
        tools=tools or fake_read_tools(),
        policy=fake_policy(),
        max_steps=max_steps,
        today=TODAY,
    )


# --- The loop ---------------------------------------------------------------------------


async def test_answer_without_tools_stops_after_one_call() -> None:
    model = ScriptedModel(answer("Hello! How can I help?"))
    result = await run(model, "Hi!")
    assert (result.answer, result.stop_reason) == ("Hello! How can I help?", "answered")
    assert len(model.calls) == 1
    assert model.calls[0]["history"] == [{"role": "user", "content": "Hi!"}]


async def test_every_call_offers_the_tools_and_todays_date() -> None:
    model = ScriptedModel(answer("Hi"))
    await run(model)
    call = model.calls[0]
    names = [t["name"] for t in call["tools"]]
    assert names == ["lookup_order", "track_shipment", "get_payments", "search_policy"]
    assert "Today is 2026-12-06" in call["instructions"]


async def test_tool_result_goes_back_to_the_model() -> None:
    model = ScriptedModel(
        wants(("track_shipment", {"order_number": "ORD-10002"})),
        answer("It arrives tomorrow."),
    )
    result = await run(model)
    assert result.stop_reason == "answered"
    assert len(model.calls) == 2
    # The second call carries the whole conversation: question, the model's own tool
    # request, and the result under the same call_id.
    second = model.calls[1]["history"]
    assert second[0] == {"role": "user", "content": "Where is ORD-10002?"}
    assert second[1]["type"] == "function_call"
    output = tool_outputs(second)["call_1"]
    assert output["order_number"] == "ORD-10002"
    assert output["shipments"][0]["estimated_delivery"] == (TODAY + timedelta(days=1)).isoformat()


async def test_two_tools_in_one_turn_both_run_in_order() -> None:
    model = ScriptedModel(
        wants(
            ("track_shipment", {"order_number": "ord-10001"}),  # lower case is fine
            ("search_policy", {"topic": "returns"}),
        ),
        answer("Delivered 8 days ago; you have 22 days left to return it."),
    )
    result = await run(model, "Can I return ORD-10001?")
    (step, _) = result.steps
    assert [r.name for r in step.tool_runs] == ["track_shipment", "search_policy"]
    assert all(r.ok for r in step.tool_runs)
    outputs = tool_outputs(model.calls[1]["history"])
    delivered_on = outputs["call_1"]["shipments"][0]["delivered_on"]
    assert delivered_on == (TODAY - timedelta(days=8)).isoformat()
    assert "30 days of delivery" in outputs["call_2"]["policy"]


async def test_unknown_order_is_a_normal_result_for_the_model() -> None:
    model = ScriptedModel(
        wants(("lookup_order", {"order_number": "ORD-99999"})), answer("Not found")
    )
    result = await run(model)
    run_ = result.steps[0].tool_runs[0]
    assert run_.ok  # the tool worked; the order just doesn't exist
    assert json.loads(run_.output) == {"error": "order_not_found", "message": "No order ORD-99999"}


@pytest.mark.parametrize(
    ("name", "arguments", "error"),
    [
        ("cancel_order", '{"order_number": "ORD-10002"}', "unknown_tool"),
        ("lookup_order", "{not json", "invalid_arguments"),
        ("lookup_order", '{"order": "ORD-10002"}', "invalid_arguments"),  # wrong field name
        ("search_policy", '{"topic": "warranty"}', "invalid_arguments"),  # not in the enum
        ("lookup_order", '{"order_number": ""}', "invalid_arguments"),
        # The number goes into a URL path: nothing that could reach another endpoint.
        ("lookup_order", '{"order_number": "../orders?email=x"}', "invalid_arguments"),
    ],
)
async def test_bad_requests_go_back_as_errors_and_the_loop_continues(
    name: str, arguments: str, error: str
) -> None:
    model = ScriptedModel(wants((name, arguments)), answer("Sorry about that."))
    result = await run(model)
    run_ = result.steps[0].tool_runs[0]
    assert not run_.ok
    assert json.loads(run_.output)["error"] == error
    assert result.stop_reason == "answered"  # the model got a chance to recover
    assert tool_outputs(model.calls[1]["history"])["call_1"]["error"] == error


async def test_unknown_tool_error_lists_the_real_tools() -> None:
    model = ScriptedModel(wants(("refund", "{}")), answer("ok"))
    result = await run(model)
    expected = "['get_payments', 'lookup_order', 'search_policy', 'track_shipment']"
    assert expected in result.steps[0].tool_runs[0].output


async def test_a_crashing_tool_is_reported_without_internal_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    model = ScriptedModel(wants(("lookup_order", {"order_number": "ORD-10002"})), answer("Sorry"))
    with caplog.at_level(logging.ERROR):
        result = await run(model, tools=fake_read_tools(exploding))
    run_ = result.steps[0].tool_runs[0]
    assert not run_.ok
    assert json.loads(run_.output) == {"error": "tool_failed", "message": "The tool failed"}
    assert "hunter2" not in run_.output  # nothing internal reaches the model or customer
    assert "hunter2" in caplog.text  # but it is in our logs


def exploding(request: Any) -> Any:
    """A bug inside a tool (here: in the HTTP layer), with a secret in its message."""
    raise RuntimeError("database password is hunter2")


async def test_step_limit_stops_a_model_that_never_finishes() -> None:
    model = ScriptedModel(wants(("search_policy", {"topic": "returns"})), repeat_last=True)
    result = await run(model, max_steps=4)
    assert result.stop_reason == "step_limit"
    assert result.answer == HANDOVER_REPLY
    assert len(model.calls) == len(result.steps) == 4  # exactly the limit, no more


async def test_an_empty_reply_hands_over() -> None:
    result = await run(ScriptedModel(answer("   ")))
    assert (result.answer, result.stop_reason) == (HANDOVER_REPLY, "empty_reply")


async def test_tokens_are_added_up_across_steps() -> None:
    model = ScriptedModel(wants(("search_policy", {"topic": "shipping"})), answer("3-7 days"))
    result = await run(model)
    assert (result.input_tokens, result.output_tokens) == (200, 30)


# --- The tools --------------------------------------------------------------------------


@pytest.mark.parametrize("tool", fake_tools().values(), ids=lambda t: t.name)
def test_schemas_follow_strict_mode_rules_and_match_the_checks(tool: Tool) -> None:
    parameters = tool.schema["parameters"]
    assert tool.schema["strict"] is True
    assert parameters["additionalProperties"] is False
    # Strict mode needs every property required; and the pydantic check must expect
    # exactly the fields the model is told about.
    assert set(parameters["required"]) == set(parameters["properties"])
    assert set(parameters["properties"]) == set(tool.args_model.model_fields)


async def test_policy_enum_matches_the_policies() -> None:
    assert set(POLICIES) == set(PolicyTopic)
    result = await SEARCH_POLICY.run(SearchPolicyArgs(topic=PolicyTopic.REFUNDS))
    assert result["policy"].startswith("Refunds go back")


# --- The real model adapter, with a fake client -------------------------------------------


def fake_response() -> Response:
    """A Responses API reply, shaped like the JSON the API sends: the model says something
    and asks for a tool in the same turn."""
    return Response.model_validate(
        {
            "id": "resp_1",
            "object": "response",
            "created_at": 1765000000,
            "model": "some-model",
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "output": [
                {
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": "Let me check.", "annotations": []}
                    ],
                },
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_abc",
                    "name": "lookup_order",
                    "arguments": '{"order_number":"ORD-10002"}',
                    "status": "completed",
                },
            ],
            "usage": {
                "input_tokens": 321,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "output_tokens": 12,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 333,
            },
        }
    )


async def test_openai_model_turns_a_response_into_a_turn() -> None:
    sent: dict[str, Any] = {}

    async def create(**kwargs: Any) -> Response:
        sent.update(kwargs)
        return fake_response()

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    model = OpenAIModel(client, "some-model")  # type: ignore[arg-type]
    history = [{"role": "user", "content": "Where is ORD-10002?"}]
    tools = [store_tools.LOOKUP_ORDER_SCHEMA]
    turn = await model.respond(instructions="be nice", history=history, tools=tools)

    assert turn.text == "Let me check."
    assert turn.tool_requests == [
        ToolRequest("call_abc", "lookup_order", '{"order_number":"ORD-10002"}')
    ]
    # Both items go back into the history, as plain dicts that a checkpoint can hold.
    assert [type(item) for item in turn.history_items] == [dict, dict]
    assert turn.history_items[1] == {
        "id": "fc_1",
        "call_id": "call_abc",
        "name": "lookup_order",
        "arguments": '{"order_number":"ORD-10002"}',
        "type": "function_call",
        "status": "completed",
    }
    assert (turn.input_tokens, turn.output_tokens) == (321, 12)
    assert sent["model"] == "some-model"
    assert sent["instructions"] == "be nice"
    assert sent["input"] == history
    assert sent["tools"] == tools
    assert sent["store"] is False  # OpenAI keeps no copy of the conversation


# --- The command ----------------------------------------------------------------------


async def test_command_prints_each_step_and_the_answer() -> None:
    first = wants(("lookup_order", {"order_number": "ORD-10002"}), ("refund", "{}"))
    model = ScriptedModel(
        dataclasses.replace(first, text="Let me check that for you."),  # talks and asks
        answer("Your lamp arrives tomorrow."),
    )
    out = io.StringIO()
    args = ask_cli.parse_args(["Where is ORD-10002?", "--engine", "hand"])
    await ask_cli.ask(args, model, fake_tools(), out, policy=fake_policy())
    text = out.getvalue()
    assert "── step 1 (100 in / 10 out tokens)" in text
    assert "says: Let me check that for you." in text
    assert '✓ lookup_order({"order_number": "ORD-10002"})' in text
    assert "✗ refund({})" in text
    assert "stop reason: answered · 2 model calls · 200 in / 30 out tokens" in text
    assert text.rstrip().endswith("Your lamp arrives tomorrow.")


def test_command_needs_an_api_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "openai_api_key", None)
    assert ask_cli.main(["Hi"]) == 1
    assert "OPENAI_API_KEY is not set" in capsys.readouterr().err


def test_command_runs_with_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_ask(
        args: Any,
        model: OpenAIModel,
        tools: Any,
        out: Any,
        triage_model: Any,
        manager: Any,
        supervisor: Any,
        *,
        policy: Any,
        flag: Any,
    ) -> None:
        seen.update(
            question=args.question,
            model=model.model,
            triage_model=triage_model.model,
            manager_model=manager.model,
            supervisor_model=supervisor.model,
            retries=args.max_retries,
            steps=args.max_steps,
            tools=sorted(tools),
        )

    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test"))
    monkeypatch.setattr(ask_cli, "resolve_secret", lambda ref: "store-token")
    monkeypatch.setattr(ask_cli, "ask", fake_ask)
    argv = ["Hi", "--model", "m", "--triage-model", "t", "--supervisor-model", "s"]
    assert ask_cli.main([*argv, "--max-retries", "1", "--max-steps", "3"]) == 0
    assert seen == {
        "question": "Hi",
        "model": "m",
        "triage_model": "t",
        "manager_model": "m",
        "supervisor_model": "s",
        "retries": 1,
        "steps": 3,
        # Triage: every tool exists; each worker is offered its own, the policy decides.
        "tools": [
            "cancel_order",
            "get_payments",
            "issue_refund",
            "lookup_order",
            "search_policy",
            "track_shipment",
        ],
    }


def test_command_needs_the_store_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(ref: str) -> str:
        raise SecretNotFound(f"secret {ref!r} is not set")

    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test"))
    monkeypatch.setattr(ask_cli, "resolve_secret", missing)
    assert ask_cli.main(["Hi"]) == 1
    assert "STORE_API_TOKEN" in capsys.readouterr().err


def test_command_reports_api_errors_in_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def refused(*args: Any, **kwargs: Any) -> None:
        raise APIConnectionError(request=httpx2.Request("POST", "https://api.openai.com"))

    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test"))
    monkeypatch.setattr(ask_cli, "resolve_secret", lambda ref: "store-token")
    monkeypatch.setattr(ask_cli, "ask", refused)
    assert ask_cli.main(["Hi"]) == 1
    assert capsys.readouterr().err.startswith("error: OpenAI refused the request")


def test_one_model_call_is_singular() -> None:
    out = io.StringIO()
    ask_cli.print_trace(AgentResult("Hi", "answered", [Step(1, "Hi", [], 5, 1)]), out)
    assert "· 1 model call ·" in out.getvalue()


# --- The real thing (only with OPENAI_API_KEY and store-api running) ----------------------


@pytest.mark.live
async def test_live_agent_looks_up_the_order(
    live_tools: dict[str, Tool], live_policy: StorePolicy, openai_client: AsyncOpenAI
) -> None:
    result = await run_agent(
        "Where is my order ORD-10002?",
        model=OpenAIModel(openai_client, settings.openai_model),
        tools=live_tools,
        policy=live_policy,
        max_steps=settings.agent_max_steps,
    )
    assert result.stop_reason == "answered"
    calls = [r for s in result.steps for r in s.tool_runs]
    assert any("10002" in r.arguments and r.ok for r in calls)

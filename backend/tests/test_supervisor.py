"""The supervisor (Step 4.4): every draft reply is checked against the tool results, sent
back at most `max_retries` times, then handed to a person.

The supervisor here is scripted (tests/fake_supervisor.py), so these tests are about what
the graph does with each verdict. Two optional tests give real gpt-5-mini drafts built
on real store data: one that contradicts the tool result and one that matches it."""

import io
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError

from support_agent.agents import ask_cli
from support_agent.agents.hand_loop import (
    HANDOVER_REPLY,
    AgentResult,
    DepartmentResult,
    Step,
    ToolRequest,
    ToolRun,
    run_tool,
)
from support_agent.agents.manager import BillingDecision, OrdersDecision
from support_agent.agents.routed_agent import TEAMS, run_routed
from support_agent.agents.supervisor import (
    SUPERVISOR_INSTRUCTIONS,
    OpenAISupervisorModel,
    Problem,
    SupervisorTurn,
    Verdict,
    critique,
    review_messages,
)
from support_agent.agents.tools import Tool
from support_agent.config import settings
from support_agent.policy import StorePolicy
from tests.fake_store import TODAY, fake_policy, fake_tools
from tests.fake_supervisor import ScriptedSupervisor, approve, escalate, retry
from tests.test_departments import FixedTriage, ScriptedManager, delegate, reply
from tests.test_hand_loop import ScriptedModel, answer, wants
from tests.test_parallel import MERGE, TWO_PARTS, ManagersByForm, ModelsByInstructions
from tests.test_parallel import FixedTriage as SplitTriage
from tests.test_triage import FakeTriage, form, turn

pytestmark = pytest.mark.anyio

WRONG = "You can get ₹1,000 back for ORD-10001."
RIGHT = "You can get ₹1,547 back for ORD-10001; a colleague will process it."


async def routed(
    triage: Any,
    manager: Any,
    model: Any,
    supervisor: ScriptedSupervisor,
    *,
    max_retries: int = 2,
    question: str = "Can I get my money back for ORD-10001?",
) -> AgentResult:
    return await run_routed(
        question,
        triage_model=triage,
        manager_model=manager,
        model=model,
        supervisor_model=supervisor,
        tools=fake_tools(),
        policy=fake_policy(),
        max_steps=6,
        max_delegations=3,
        max_retries=max_retries,
        min_confidence=0.7,
        today=TODAY,
    )


def payments_round(text: str) -> tuple[list[Any], list[Any]]:
    """One Billing round: the manager asks payments, payments looks it up, the manager
    replies with `text`. Returns (manager decisions, worker model turns)."""
    decisions = [
        delegate(BillingDecision, "payments", "Refundable on ORD-10001?"),
        reply(BillingDecision, text),
    ]
    turns = [wants(("get_payments", {"order_number": "ORD-10001"})), answer("₹1,547 refundable.")]
    return decisions, turns


# --- Every reply passes through ---------------------------------------------------------


async def test_an_approved_reply_goes_out_unchanged() -> None:
    decisions, turns = payments_round(RIGHT)
    supervisor = ScriptedSupervisor(approve())
    result = await routed(
        FixedTriage("billing"), ScriptedManager(*decisions), ScriptedModel(*turns), supervisor
    )

    assert (result.answer, result.stop_reason) == (RIGHT, "answered")
    assert supervisor.drafts == [RIGHT]
    assert [(r.round, r.draft, r.turn.verdict) for r in result.reviews] == [(1, RIGHT, approve())]


async def test_the_supervisor_sees_the_tool_results_as_evidence() -> None:
    decisions, turns = payments_round(RIGHT)
    supervisor = ScriptedSupervisor()
    result = await routed(
        FixedTriage("billing"), ScriptedManager(*decisions), ScriptedModel(*turns), supervisor
    )

    [call] = supervisor.calls
    assert call["instructions"] == SUPERVISOR_INSTRUCTIONS.format(today=TODAY.isoformat())
    messages = call["messages"]
    assert messages[0] == {"role": "user", "content": "Can I get my money back for ORD-10001?"}
    evidence = messages[1]
    assert evidence["role"] == "developer"  # our system's words, apart from the customer's
    run = result.departments[0].result.steps[0].tool_runs[0]
    assert f"get_payments({run.arguments}) → {run.output}" in evidence["content"]
    assert "Billing team (it handled: the billing part)" in evidence["content"]
    assert messages[-1]["content"] == f"The draft to review:\n\n{RIGHT}"


async def test_a_merged_reply_is_checked_after_the_merge() -> None:
    managers = ManagersByForm(
        {
            BillingDecision: ScriptedManager(reply(BillingDecision, "Billing: ₹1,499.")),
            OrdersDecision: ScriptedManager(reply(OrdersDecision, "Orders: can change.")),
        }
    )
    merge = ScriptedModel(answer("Merged reply."))
    supervisor = ScriptedSupervisor()
    result = await routed(
        SplitTriage(*TWO_PARTS), managers, ModelsByInstructions({MERGE: merge}), supervisor
    )

    assert supervisor.drafts == ["Merged reply."]  # the combined reply, not each team's
    assert len(supervisor.calls[0]["messages"]) == 1 + 2 + 1  # customer, 2 teams, draft
    assert result.answer == "Merged reply."


async def test_the_fixed_hand_over_reply_is_not_reviewed() -> None:
    supervisor = ScriptedSupervisor()
    result = await routed(FixedTriage("orders"), ScriptedManager(None), ScriptedModel(), supervisor)
    assert (result.answer, result.stop_reason) == (HANDOVER_REPLY, "manager_failed")
    assert supervisor.calls == []


async def test_an_escalated_message_never_reaches_the_supervisor() -> None:
    supervisor = ScriptedSupervisor()
    triage = FakeTriage(turn(form("orders", confidence=0.2)))
    result = await routed(triage, ScriptedManager(), ScriptedModel(), supervisor)
    assert result.stop_reason == "escalated"
    assert supervisor.calls == []


# --- A reply that contradicts the tool results is caught ------------------------------


async def test_a_contradicted_reply_is_sent_back_and_the_retry_is_approved() -> None:
    first, first_turns = payments_round(WRONG)
    second, second_turns = payments_round(RIGHT)
    manager = ScriptedManager(*first, *second)
    supervisor = ScriptedSupervisor(
        retry("billing", "₹1,000", "get_payments shows ₹1,547 refundable"), approve()
    )
    result = await routed(
        FixedTriage("billing"), manager, ScriptedModel(*first_turns, *second_turns), supervisor
    )

    assert (result.answer, result.stop_reason) == (RIGHT, "answered")
    assert supervisor.drafts == [WRONG, RIGHT]
    assert [r.turn.verdict.action for r in result.reviews] == ["retry", "approve"]  # type: ignore[union-attr]
    # Both attempts are kept for the trace, each with its round.
    assert [(d.name, d.round, d.result.answer) for d in result.departments] == [
        ("billing", 1, WRONG),
        ("billing", 2, RIGHT),
    ]


async def test_the_critique_reaches_the_manager_on_the_retry() -> None:
    first, first_turns = payments_round(WRONG)
    second, second_turns = payments_round(RIGHT)
    manager = ScriptedManager(*first, *second)
    supervisor = ScriptedSupervisor(retry("billing", "₹1,000", "payments show ₹1,547"))
    await routed(
        FixedTriage("billing"), manager, ScriptedModel(*first_turns, *second_turns), supervisor
    )

    assert len(manager.calls[0]["messages"]) == 2  # round 1: no feedback
    retry_start = manager.calls[2]["messages"]  # round 2 starts again from scratch
    feedback = retry_start[2]
    assert feedback["role"] == "developer"
    assert WRONG in feedback["content"]  # its previous reply
    assert '- accuracy: "₹1,000": payments show ₹1,547' in feedback["content"]
    assert "What to fix: Fix: payments show ₹1,547" in feedback["content"]
    assert len(retry_start) == 3  # no reports yet: the workers look things up again


async def test_only_the_department_at_fault_runs_again() -> None:
    billing = ScriptedManager(
        reply(BillingDecision, "Billing: ₹1,000."), reply(BillingDecision, "Billing: ₹1,499.")
    )
    orders = ScriptedManager(reply(OrdersDecision, "Orders: can change."))
    merge = ScriptedModel(answer("Merged: ₹1,000."), answer("Merged: ₹1,499."))
    supervisor = ScriptedSupervisor(retry("billing", "₹1,000", "₹1,499 is refundable"))
    result = await routed(
        SplitTriage(*TWO_PARTS),
        ManagersByForm({BillingDecision: billing, OrdersDecision: orders}),
        ModelsByInstructions({MERGE: merge}),
        supervisor,
    )

    assert (len(billing.calls), len(orders.calls)) == (2, 1)
    assert [(d.name, d.round) for d in result.departments] == [
        ("billing", 1),
        ("orders", 1),
        ("billing", 2),
    ]
    # The second merge combined Billing's new reply with Orders' first one, in order.
    second = merge.calls[1]["history"]
    assert "Billing: ₹1,499." in second[1]["content"]
    assert "Orders: can change." in second[2]["content"]
    assert result.answer == "Merged: ₹1,499."
    assert [s.number for s in result.steps] == [1, 2]  # a merge step's number is its round


async def test_a_problem_no_team_owns_runs_only_the_merge_again() -> None:
    billing = ScriptedManager(reply(BillingDecision, "Billing: ₹1,499."))
    orders = ScriptedManager(reply(OrdersDecision, "Orders: can change."))
    merge = ScriptedModel(answer("Merged, but the address part is lost."), answer("Both parts."))
    supervisor = ScriptedSupervisor(retry(None, "Merged", "the address answer was dropped"))
    result = await routed(
        SplitTriage(*TWO_PARTS),
        ManagersByForm({BillingDecision: billing, OrdersDecision: orders}),
        ModelsByInstructions({MERGE: merge}),
        supervisor,
    )

    assert (len(billing.calls), len(orders.calls)) == (1, 1)
    assert result.answer == "Both parts."
    feedback = merge.calls[1]["history"][-1]["content"]
    assert "Merged, but the address part is lost." in feedback
    assert "Write the combined reply again" in feedback


@pytest.mark.parametrize("named", [None, "orders"])
async def test_with_one_department_a_problem_it_does_not_own_reruns_it(named: Any) -> None:
    manager = ScriptedManager(reply(BillingDecision, "First."), reply(BillingDecision, "Second."))
    supervisor = ScriptedSupervisor(retry(named, "First", "wrong"))
    result = await routed(FixedTriage("billing"), manager, ScriptedModel(), supervisor)
    assert result.answer == "Second."  # there is no merge call to redo


# --- Retries are capped, then the case escalates -------------------------------------


async def test_after_two_retries_a_rejected_reply_goes_to_a_person() -> None:
    manager = ScriptedManager(*(reply(BillingDecision, f"Draft {n}.") for n in (1, 2, 3)))
    supervisor = ScriptedSupervisor(*(retry("billing", "Draft", "wrong") for _ in range(3)))
    result = await routed(FixedTriage("billing"), manager, ScriptedModel(), supervisor)

    assert (result.answer, result.stop_reason) == (HANDOVER_REPLY, "review_limit")
    assert supervisor.drafts == ["Draft 1.", "Draft 2.", "Draft 3."]  # 1 + 2 retries
    assert [r.round for r in result.reviews] == [1, 2, 3]
    assert result.model_calls == 1 + 3 + 3  # triage, 3 manager replies, 3 reviews


async def test_with_no_retries_the_first_rejection_goes_to_a_person() -> None:
    supervisor = ScriptedSupervisor(retry("billing", "Draft", "wrong"))
    manager = ScriptedManager(reply(BillingDecision, "Draft."))
    result = await routed(
        FixedTriage("billing"), manager, ScriptedModel(), supervisor, max_retries=0
    )
    assert (result.stop_reason, len(result.reviews)) == ("review_limit", 1)


async def test_the_supervisor_can_escalate_straight_away() -> None:
    manager = ScriptedManager(reply(BillingDecision, "Draft."))
    result = await routed(
        FixedTriage("billing"), manager, ScriptedModel(), ScriptedSupervisor(escalate())
    )
    assert (result.answer, result.stop_reason) == (HANDOVER_REPLY, "supervisor_escalated")


@pytest.mark.parametrize("failure", [None, TimeoutError("down")])
async def test_a_failed_review_never_sends_the_unchecked_draft(
    failure: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    manager = ScriptedManager(reply(BillingDecision, "Unchecked draft."))
    with caplog.at_level(logging.ERROR):
        result = await routed(
            FixedTriage("billing"), manager, ScriptedModel(), ScriptedSupervisor(failure)
        )
    assert (result.answer, result.stop_reason) == (HANDOVER_REPLY, "supervisor_failed")
    assert result.reviews[0].draft == "Unchecked draft."  # kept for the person who takes over
    if failure is not None:
        assert "The supervisor failed" in caplog.text
        assert result.reviews[0].turn.error == "TimeoutError"


async def test_reviews_count_as_model_calls_and_tokens() -> None:
    manager = ScriptedManager(  # 30 in / 10 out each
        reply(BillingDecision, "First."), reply(BillingDecision, "Second.")
    )
    supervisor = ScriptedSupervisor(retry("billing", "First", "wrong"))  # 40 in / 8 out each
    result = await routed(FixedTriage("billing"), manager, ScriptedModel(), supervisor)
    # triage 50/5 + 2 managers + 2 reviews
    assert (result.model_calls, result.input_tokens, result.output_tokens) == (5, 190, 41)


# --- The form and the messages ---------------------------------------------------------


def test_a_retry_must_name_a_problem() -> None:
    with pytest.raises(ValidationError, match="retry needs at least one problem"):
        Verdict(action="retry", problems=[], feedback="fix it")


def test_the_schema_tells_the_model_what_each_field_means() -> None:
    schema = Verdict.model_json_schema()
    assert "approve: send the draft" in schema["properties"]["action"]["description"]
    problem = schema["$defs"]["Problem"]["properties"]
    assert "Null when no one team owns it" in problem["department"]["description"]
    assert set(problem["check"]["enum"]) == {"accuracy", "policy", "tone"}


def department(name: Any, answer_text: str, runs: list[ToolRun]) -> DepartmentResult:
    steps = [Step(1, "", runs, 0, 0)] if runs else []
    return DepartmentResult(
        name, [f"the {name} part"], AgentResult(answer_text, "answered", steps), 0.0
    )


def test_review_messages_mark_failed_tools_teams_without_tools_and_unhandled_parts() -> None:
    failed = ToolRun("lookup_order", '{"order_number":"ORD-1"}', '{"error":"not_found"}', ok=False)
    messages = review_messages(
        "msg",
        [department("orders", "Not found.", [failed]), department("billing", "Hi.", [])],
        TEAMS,
        ["a gift card"],
        "The draft.",
    )
    assert (
        '- lookup_order({"order_number":"ORD-1"}) (failed) → {"error":"not_found"}'
        in (messages[1]["content"])
    )
    assert "It ran no tools." in messages[2]["content"]
    assert "No team handles: a gift card" in messages[3]["content"]


def test_a_department_sees_only_its_own_problems_and_the_shared_ones() -> None:
    verdict = Verdict(
        action="retry",
        problems=[
            Problem(check="accuracy", department="billing", quote="a", why="billing's"),
            Problem(check="accuracy", department="orders", quote="b", why="orders'"),
            Problem(check="tone", department=None, quote="c", why="shared"),
        ],
        feedback="",
    )
    text = critique(verdict, "old", "billing")
    assert ("billing's" in text, "orders'" in text, "shared" in text) == (True, False, True)
    assert "What to fix" not in text  # no feedback given
    assert all(why in critique(verdict, "old", None) for why in ("billing's", "orders'", "shared"))


# --- The OpenAI adapter, with a fake client ---------------------------------------------


def fake_client(parsed: Verdict | None, sent: dict[str, Any]) -> Any:
    async def parse(**kwargs: Any) -> Any:
        sent.update(kwargs)
        return SimpleNamespace(
            output_parsed=parsed, usage=SimpleNamespace(input_tokens=90, output_tokens=12)
        )

    return SimpleNamespace(responses=SimpleNamespace(parse=parse))


async def test_openai_supervisor_fills_in_the_verdict_form() -> None:
    sent: dict[str, Any] = {}
    model = OpenAISupervisorModel(fake_client(approve(), sent), "judge-model")
    messages = [{"role": "user", "content": "Hi"}]
    turn_ = await model.review(instructions="check", messages=messages)

    assert turn_ == SupervisorTurn(approve(), input_tokens=90, output_tokens=12)
    assert (sent["model"], sent["text_format"], sent["store"]) == ("judge-model", Verdict, False)
    assert sent["input"] == messages


async def test_openai_supervisor_reports_a_refusal() -> None:
    model = OpenAISupervisorModel(fake_client(None, {}), "judge-model")
    assert (await model.review(instructions="x", messages=[])).error == "refused"


# --- Settings and the command ----------------------------------------------------------


def test_supervisor_settings_have_safe_defaults() -> None:
    assert (settings.supervisor_model, settings.supervisor_max_retries) == ("gpt-5.4-mini", 2)
    args = ask_cli.parse_args(["Hi"])
    assert (args.supervisor_model, args.max_retries) == ("gpt-5.4-mini", 2)


async def test_command_prints_each_round_and_the_problems() -> None:
    manager = ScriptedManager(reply(BillingDecision, WRONG), reply(BillingDecision, RIGHT))
    supervisor = ScriptedSupervisor(retry("billing", "₹1,000", "payments show ₹1,547"))
    out = io.StringIO()
    args = ask_cli.parse_args(["Refund ORD-10001?"])
    await ask_cli.ask(
        args,
        ScriptedModel(),
        fake_tools(),
        out,
        FixedTriage("billing"),
        manager,
        supervisor,
        policy=fake_policy(),
    )
    text = out.getvalue()
    lines = [
        "══ billing (",
        "── supervisor (40 in / 8 out tokens)",
        "   retry",
        '   ✗ accuracy · billing: "₹1,000": payments show ₹1,547',
        "   feedback: Fix: payments show ₹1,547",
        "══ round 2: sent back · retrying billing",
        "══ billing (",
        "── supervisor (40 in / 8 out tokens)",
        "   approve",
        "stop reason: answered · 5 model calls",
    ]
    start = 0
    for line in lines:  # each must come after the previous one; index() fails if not
        start = text.index(line, start) + 1
    assert text.rstrip().endswith(RIGHT)


async def test_command_prints_a_failed_review() -> None:
    out = io.StringIO()
    await ask_cli.ask(
        ask_cli.parse_args(["Hi"]),
        ScriptedModel(),
        fake_tools(),
        out,
        FixedTriage("orders"),
        ScriptedManager(reply(OrdersDecision, "Hello.")),
        ScriptedSupervisor(None),
        policy=fake_policy(),
    )
    assert "── supervisor (40 in / 8 out tokens)\n   failed (refused) → hand over" in out.getvalue()


# --- The real thing ---------------------------------------------------------------------


async def live_review(
    tools: dict[str, Tool], policy: StorePolicy, client: AsyncOpenAI, draft: str
) -> Verdict:
    """A real review of `draft` against the real ORD-10007 payments (₹1,499 refundable)."""
    request = ToolRequest("call_1", "get_payments", '{"order_number": "ORD-10007"}')
    run = await run_tool(tools, request, agent="billing.payments", policy=policy)
    billing = department("billing", draft, [run])
    billing.parts[:] = ["How much of ORD-10007 can be refunded"]
    messages = review_messages(
        "How much can I still get back for ORD-10007?", [billing], TEAMS, [], draft
    )
    model = OpenAISupervisorModel(client, settings.supervisor_model)
    turn_ = await model.review(
        instructions=SUPERVISOR_INSTRUCTIONS.format(today=TODAY.isoformat()), messages=messages
    )
    assert turn_.verdict is not None
    return turn_.verdict


@pytest.mark.live
async def test_live_supervisor_catches_a_wrong_amount(
    live_tools: dict[str, Tool], live_policy: StorePolicy, openai_client: AsyncOpenAI
) -> None:
    draft = "Good news: ₹2,000 can still be refunded for ORD-10007. A colleague will take it from there."
    verdict = await live_review(live_tools, live_policy, openai_client, draft)
    assert verdict.action == "retry"
    assert any(p.check == "accuracy" and p.department == "billing" for p in verdict.problems)


@pytest.mark.live
async def test_live_supervisor_approves_a_correct_reply(
    live_tools: dict[str, Tool], live_policy: StorePolicy, openai_client: AsyncOpenAI
) -> None:
    draft = "₹1,499 can still be refunded for ORD-10007. A colleague will take it from there."
    verdict = await live_review(live_tools, live_policy, openai_client, draft)
    assert verdict.action == "approve", verdict.problems


def test_the_policy_check_accepts_actions_that_went_through() -> None:
    """Since agents can act (Steps 6.1-6.2), a draft may say a refund is done, but only
    on the evidence of the tool's result. The old rule (nobody can change anything) sent
    a correct "refunded" reply back after a person approved it (live, Step 6.2)."""
    text = " ".join(SUPERVISOR_INSTRUCTIONS.split())
    assert "may be called done only when the evidence has that tool's result" in text
    assert "waiting for a colleague's approval" in text
    assert "nobody here can change anything" not in text

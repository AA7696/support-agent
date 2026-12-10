"""Parallel branches and merging (Step 4.3): one message, several departments at the
same time, one reply.

Branches interleave their awaits, so the order of model calls *across* branches changes
from run to run. These fakes therefore pick their script by who is asking (the manager's
form, the worker named in the instructions, or the merge instructions), never by call
order. One optional test sends a real two-part message through the whole system."""

import asyncio
import io
import logging
import time
from typing import Any

import pytest
from openai import AsyncOpenAI

from support_agent.agents import ask_cli
from support_agent.agents.hand_loop import HANDOVER_REPLY, AgentResult, ModelTurn
from support_agent.agents.manager import (
    BillingDecision,
    ManagerDecision,
    ManagerTurn,
    OrdersDecision,
)
from support_agent.agents.routed_agent import merge_messages, run_routed
from support_agent.agents.tools import Tool
from support_agent.agents.triage import Category, Request, Triage, TriageTurn
from support_agent.config import settings
from support_agent.policy import StorePolicy
from tests.fake_store import TODAY, fake_policy, fake_tools
from tests.fake_supervisor import ScriptedSupervisor
from tests.test_departments import ScriptedManager, delegate, reply
from tests.test_hand_loop import ScriptedModel, answer

pytestmark = pytest.mark.anyio

MERGE = "You write the final reply"  # a phrase from the merge instructions


class FixedTriage:
    """Splits every message into the given (category, part) requests."""

    def __init__(self, *requests: tuple[Category, str], suspicion: str = ""):
        form = Triage(
            requests=[Request(category=c, part=p) for c, p in requests],
            urgency="normal",
            mood="calm",
            confidence=0.95,
            reason="r",
            suspicious=bool(suspicion),
            suspicion=suspicion,
        )
        self.turn = TriageTurn(form, input_tokens=50, output_tokens=5)

    async def classify(self, message: str) -> TriageTurn:
        return self.turn


class ManagersByForm:
    """One scripted manager per department, chosen by the form it is asked to fill in.
    `delay` makes every decision wait, to show the departments overlap in time."""

    def __init__(self, managers: dict[type[ManagerDecision], ScriptedManager], delay: float = 0):
        self.managers = managers
        self.delay = delay

    async def decide(
        self, *, instructions: str, messages: list[dict[str, Any]], form: type[ManagerDecision]
    ) -> ManagerTurn:
        await asyncio.sleep(self.delay)
        return await self.managers[form].decide(
            instructions=instructions, messages=messages, form=form
        )


class ModelsByInstructions:
    """One scripted model per agent, chosen by a phrase in its instructions."""

    def __init__(self, models: dict[str, ScriptedModel]):
        self.models = models

    async def respond(
        self, *, instructions: str, history: list[Any], tools: list[dict[str, Any]]
    ) -> ModelTurn:
        for phrase, model in self.models.items():
            if phrase in instructions:
                return await model.respond(instructions=instructions, history=history, tools=tools)
        raise AssertionError(f"no scripted model for: {instructions[:80]}")


class FailingModel:
    async def respond(self, **_: Any) -> ModelTurn:
        raise TimeoutError("merge model down")


TWO_PARTS: tuple[tuple[Category, str], ...] = (
    ("billing", "Refund for ORD-10007"),
    ("orders", "New address for ORD-10005"),
)
MESSAGE = "Refund ORD-10007 please, and change the address on ORD-10005."


def both_reply(delay: float = 0) -> tuple[ManagersByForm, dict[type[ManagerDecision], Any]]:
    managers = {
        BillingDecision: ScriptedManager(reply(BillingDecision, "Billing: ₹1,499 refundable.")),
        OrdersDecision: ScriptedManager(reply(OrdersDecision, "Orders: address can change.")),
    }
    return ManagersByForm(managers, delay), managers


async def routed(triage: FixedTriage, managers: Any, model: Any) -> AgentResult:
    return await run_routed(
        MESSAGE,
        triage_model=triage,
        manager_model=managers,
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


# --- Fan-out, fan-in -------------------------------------------------------------------


async def test_both_departments_answer_and_one_merged_reply_goes_out() -> None:
    managers, by_form = both_reply()
    merge = ScriptedModel(answer("Hi! ₹1,499 is refundable, and the address can change."))
    result = await routed(FixedTriage(*TWO_PARTS), managers, ModelsByInstructions({MERGE: merge}))

    assert (result.routes, result.stop_reason) == (["billing", "orders"], "answered")
    assert result.answer == "Hi! ₹1,499 is refundable, and the address can change."
    assert [(d.name, d.parts) for d in result.departments] == [
        ("billing", ["Refund for ORD-10007"]),
        ("orders", ["New address for ORD-10005"]),
    ]
    assert [s.agent for s in result.steps] == ["merge"]
    # The merge call read the customer's message and both replies, in triage's order.
    history = merge.calls[0]["history"]
    assert history[0] == {"role": "user", "content": MESSAGE}
    assert "Billing team (it handled: Refund for ORD-10007)" in history[1]["content"]
    assert "Billing: ₹1,499 refundable." in history[1]["content"]
    assert "Orders: address can change." in history[2]["content"]
    assert merge.calls[0]["tools"] == []  # merging looks nothing up
    # Each department saw the whole message but was told which part is its own.
    billing_messages = by_form[BillingDecision].calls[0]["messages"]
    assert billing_messages[0]["content"] == MESSAGE
    assert "- Refund for ORD-10007" in billing_messages[1]["content"]
    assert "ORD-10005" not in billing_messages[1]["content"]


async def test_departments_run_at_the_same_time() -> None:
    # Each department takes 0.6 s. The graph's own work adds about 0.15 s under coverage, so
    # the delay must be large enough that the two cases stay far apart (0.3 s was too tight).
    managers, _ = both_reply(delay=0.6)
    merge = ScriptedModel(answer("Both done."))
    started = time.perf_counter()
    result = await routed(FixedTriage(*TWO_PARTS), managers, ModelsByInstructions({MERGE: merge}))
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0  # one after the other would take at least 1.2 s
    assert all(d.seconds >= 0.6 for d in result.departments)
    assert result.seconds >= 0.6


async def test_results_come_back_in_triage_order_not_finishing_order() -> None:
    # Orders is asked first but is the slow one: it still comes first.
    slow_orders = ScriptedManager(reply(OrdersDecision, "Orders reply"))

    class SlowOrders(ManagersByForm):
        async def decide(self, **kwargs: Any) -> ManagerTurn:
            if kwargs["form"] is OrdersDecision:
                await asyncio.sleep(0.2)
            return await super().decide(**kwargs)

    managers = SlowOrders(
        {OrdersDecision: slow_orders, BillingDecision: ScriptedManager(reply(BillingDecision, "B"))}
    )
    triage = FixedTriage(("orders", "Where is ORD-10002?"), ("billing", "Refund ORD-10007"))
    merge = ScriptedModel(answer("merged"))
    result = await routed(triage, managers, ModelsByInstructions({MERGE: merge}))
    assert [d.name for d in result.departments] == ["orders", "billing"]


async def test_workers_in_both_departments_run_with_their_own_scripts() -> None:
    managers = ManagersByForm(
        {
            BillingDecision: ScriptedManager(
                delegate(BillingDecision, "payments", "Refundable on ORD-10001?"),
                reply(BillingDecision, "₹1,199 refundable."),
            ),
            OrdersDecision: ScriptedManager(
                delegate(OrdersDecision, "tracking", "Where is ORD-10002?"),
                reply(OrdersDecision, "Arrives tomorrow."),
            ),
        }
    )
    model = ModelsByInstructions(
        {
            "payments worker": ScriptedModel(answer("₹1,199 still refundable.")),
            "tracking worker": ScriptedModel(answer("Out for delivery.")),
            MERGE: ScriptedModel(answer("₹1,199 refundable; it arrives tomorrow.")),
        }
    )
    triage = FixedTriage(("billing", "Refund ORD-10001"), ("orders", "Where is ORD-10002?"))
    result = await routed(triage, managers, model)

    labels = [[s.agent for s in d.result.steps] for d in result.departments]
    assert labels == [["billing.payments"], ["orders.tracking"]]
    # triage, 4 manager calls, 2 workers, merge, supervisor
    assert result.model_calls == 1 + 4 + 2 + 1 + 1


async def test_two_parts_for_one_department_make_one_branch() -> None:
    billing = ScriptedManager(reply(BillingDecision, "Both answered."))
    managers = ManagersByForm({BillingDecision: billing})
    triage = FixedTriage(("billing", "Refund ORD-10007"), ("billing", "Was I charged twice?"))
    result = await routed(triage, managers, ModelsByInstructions({}))  # no merge needed

    assert result.answer == "Both answered."
    assert len(billing.calls) == 1
    note = billing.calls[0]["messages"][1]["content"]
    assert "- Refund ORD-10007\n- Was I charged twice?" in note


async def test_one_department_needs_no_merge_call() -> None:
    managers, _ = both_reply()
    model = ModelsByInstructions({})  # any merge call would fail the test
    result = await routed(FixedTriage(("orders", "Where is ORD-10002?")), managers, model)
    assert (result.answer, result.steps) == ("Orders: address can change.", [])


async def test_a_part_no_department_handles_is_mentioned_in_the_merge() -> None:
    managers, _ = both_reply()
    merge = ScriptedModel(answer("Your address can change; a colleague will help with the rest."))
    triage = FixedTriage(("orders", "New address"), ("other", "Gift cards?"))
    result = await routed(triage, managers, ModelsByInstructions({MERGE: merge}))

    assert result.routes == ["orders"]
    assert result.plan is not None and result.plan.unhandled == ["Gift cards?"]
    assert merge.calls[0]["history"][-1] == {
        "role": "developer",
        "content": "No team handles: Gift cards?",
    }
    # The reply says a colleague will help with the rest, so a person must see it (8.2).
    assert result.stop_reason == "partly_answered"


async def test_a_message_every_team_handles_is_simply_answered() -> None:
    managers, _ = both_reply()
    merge = ScriptedModel(answer("Both answered."))
    result = await routed(FixedTriage(*TWO_PARTS), managers, ModelsByInstructions({MERGE: merge}))
    assert result.stop_reason == "answered"


async def test_a_department_that_hands_over_sets_the_stop_reason() -> None:
    managers = ManagersByForm(
        {
            BillingDecision: ScriptedManager(None),  # the Billing manager fails
            OrdersDecision: ScriptedManager(reply(OrdersDecision, "Address can change.")),
        }
    )
    merge = ScriptedModel(answer("merged"))
    result = await routed(FixedTriage(*TWO_PARTS), managers, ModelsByInstructions({MERGE: merge}))

    assert result.stop_reason == "manager_failed"  # a person must still follow up
    assert HANDOVER_REPLY in merge.calls[0]["history"][1]["content"]


@pytest.mark.parametrize(
    "merge_model", [FailingModel(), ScriptedModel(answer("  "))], ids=["fails", "empty"]
)
async def test_a_failed_merge_falls_back_to_the_replies_in_order(
    merge_model: Any, caplog: pytest.LogCaptureFixture
) -> None:
    managers, _ = both_reply()
    with caplog.at_level(logging.ERROR):
        result = await routed(FixedTriage(*TWO_PARTS), managers, merge_model)
    assert result.answer == "Billing: ₹1,499 refundable.\n\nOrders: address can change."
    if isinstance(merge_model, FailingModel):
        assert "Merging the replies failed" in caplog.text


def test_merge_messages_without_unhandled_parts_has_no_note() -> None:
    messages = merge_messages("Hi", [], [])
    assert messages == [{"role": "user", "content": "Hi"}]


# --- The command ----------------------------------------------------------------------


async def test_command_prints_each_department_and_the_parallel_times() -> None:
    managers, _ = both_reply()
    merge = ScriptedModel(answer("One reply."))
    out = io.StringIO()
    args = ask_cli.parse_args([MESSAGE])
    await ask_cli.ask(
        args,
        ModelsByInstructions({MERGE: merge}),
        fake_tools(),
        out,
        FixedTriage(*TWO_PARTS),
        managers,
        ScriptedSupervisor(),
        policy=fake_policy(),
    )
    text = out.getvalue()
    lines = [
        "triage: normal · calm · 0.95 → billing, orders",
        "   · billing: Refund for ORD-10007",
        "   · orders: New address for ORD-10005",
        "══ billing (",
        "── billing.manager",
        "══ orders (",
        "── orders.manager",
        "── step 1 · merge",
        "   merges the departments' replies into one",
        "── supervisor (40 in / 8 out tokens)",
        "   approve",
        "══ in parallel: billing ",
        "stop reason: answered · 5 model calls",
    ]
    positions = [text.index(line) for line in lines]
    assert positions == sorted(positions)
    assert text.rstrip().endswith("One reply.")


# --- The real thing ---------------------------------------------------------------------


@pytest.mark.live
async def test_live_two_part_message_runs_both_departments(
    live_tools: dict[str, Tool], live_policy: StorePolicy, openai_client: AsyncOpenAI
) -> None:
    from support_agent.agents.hand_loop import OpenAIModel
    from support_agent.agents.manager import OpenAIManagerModel
    from support_agent.agents.supervisor import OpenAISupervisorModel
    from support_agent.agents.triage import OpenAITriageModel

    result = await run_routed(
        "I want a refund for ORD-10007, and can you change the delivery address on ORD-10005?",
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
    assert (result.routes, result.stop_reason) == (["billing", "orders"], "answered")
    assert [s.agent for s in result.steps] == ["merge"]
    assert "1,499" in result.answer  # from Billing
    # Parallel: the whole run took less than the two departments one after the other.
    assert result.seconds < sum(d.seconds for d in result.departments)

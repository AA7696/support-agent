"""The policy engine (Step 6.1): the rules as a table of cases, the gate in run_tool that
nothing gets past, facts from the store instead of the model, and failing closed."""

import json
import uuid
from datetime import date, timedelta
from typing import Any

import httpx2
import pytest
from langgraph.errors import GraphInterrupt
from pydantic import BaseModel, ValidationError

from support_agent.agents.departments import DEPARTMENTS
from support_agent.agents.hand_loop import ToolRequest, ToolRun, run_tool
from support_agent.agents.store_tools import RefundArgs, make_tools
from support_agent.agents.tools import Tool
from support_agent.approvals import ApprovalDecision, ApprovalRequest
from support_agent.db.models import PolicyDecision
from support_agent.policy import (
    DEFAULT_RULES,
    NO_RULES,
    OrderFacts,
    PolicyResult,
    PolicyRules,
    ToolCallRecord,
    allowed_tools,
    check,
    order_facts,
)
from tests.fake_store import TODAY, error, fake_policy, fake_store, store_handler

pytestmark = pytest.mark.anyio

ALLOW, DENY, NEEDS = (
    PolicyDecision.ALLOW,
    PolicyDecision.DENY,
    PolicyDecision.NEEDS_APPROVAL,
)
DESK = "billing.refund_desk"


def delivered(days_ago: int, refundable: int = 150_000, carrier: str = "damaged") -> OrderFacts:
    """Delivered; by default the carrier marked the parcel damaged, the reason the store
    can vouch for (Step 8.2)."""
    return OrderFacts(
        "delivered", TODAY - timedelta(days=days_ago), refundable, frozenset({carrier})
    )


# --- check(): the rules as a table --------------------------------------------------------


@pytest.mark.parametrize(
    ("agent", "tool", "args", "facts", "decision", "rule"),
    [
        # Who may use what.
        ("orders.tracking", "lookup_order", {}, None, ALLOW, "allowed_tool"),
        ("billing.refunds", "issue_refund", {"amount_paise": 100}, delivered(1), DENY, "not_your_tool"),
        ("orders.tracking", "cancel_order", {}, None, DENY, "not_your_tool"),
        ("someone.else", "lookup_order", {}, None, DENY, "not_your_tool"),
        # Refunds: limit, window, what's left, delivery.
        (DESK, "issue_refund", {"amount_paise": 50_000}, delivered(5), ALLOW, "within_refund_rules"),
        (DESK, "issue_refund", {"amount_paise": 200_000}, delivered(5, 300_000), ALLOW, "within_refund_rules"),
        (DESK, "issue_refund", {"amount_paise": 200_001}, delivered(5, 300_000), NEEDS, "over_refund_limit"),
        (DESK, "issue_refund", {"amount_paise": None}, delivered(5, 250_000), NEEDS, "over_refund_limit"),
        (DESK, "issue_refund", {"amount_paise": None}, delivered(5, 150_000), ALLOW, "within_refund_rules"),
        (DESK, "issue_refund", {"amount_paise": 100}, delivered(30), ALLOW, "within_refund_rules"),
        (DESK, "issue_refund", {"amount_paise": 100}, delivered(31), DENY, "outside_refund_window"),
        (DESK, "issue_refund", {"amount_paise": 200_000}, delivered(5, 100_000), DENY, "exceeds_refundable"),
        (DESK, "issue_refund", {"amount_paise": None}, delivered(5, 0), DENY, "nothing_to_refund"),
        (DESK, "issue_refund", {"amount_paise": 100}, OrderFacts("shipped", None, 9_000), NEEDS, "not_delivered"),
        (DESK, "issue_refund", {"amount_paise": 100}, None, DENY, "facts_unavailable"),
        # A reason the store recorded (Step 8.2): damaged or lost; anything else waits.
        (DESK, "issue_refund", {"amount_paise": 100}, delivered(5, carrier="delivered"), NEEDS, "no_recorded_reason"),
        (DESK, "issue_refund", {"amount_paise": 100}, delivered(5, carrier="lost"), ALLOW, "within_refund_rules"),
        (DESK, "issue_refund", {"amount_paise": 300_000}, delivered(5, 300_000, carrier="delivered"), NEEDS, "over_refund_limit"),
        (DESK, "issue_refund", {"amount_paise": 100}, delivered(31, carrier="delivered"), DENY, "outside_refund_window"),
        # Cancelling: only before shipping.
        ("orders.cancellations", "cancel_order", {}, OrderFacts("processing", None, 1), ALLOW, "not_shipped"),
        ("orders.cancellations", "cancel_order", {}, OrderFacts("pending_payment", None, 0), ALLOW, "not_shipped"),
        ("orders.cancellations", "cancel_order", {}, OrderFacts("shipped", None, 1), DENY, "already_shipped"),
        ("orders.cancellations", "cancel_order", {}, delivered(1), DENY, "already_shipped"),
        ("orders.cancellations", "cancel_order", {}, OrderFacts("cancelled", None, 0), DENY, "already_cancelled"),
    ],
)  # fmt: skip
def test_the_default_rules(
    agent: str,
    tool: str,
    args: dict[str, Any],
    facts: OrderFacts | None,
    decision: PolicyDecision,
    rule: str,
) -> None:
    result = check(DEFAULT_RULES, agent, tool, args, facts, TODAY)
    assert (result.decision, result.rule) == (decision, rule)
    assert result.reason  # always a sentence to explain to the customer


def test_rules_are_data_so_another_tenant_decides_differently() -> None:
    strict = DEFAULT_RULES.model_copy(
        update={"refund_auto_limit_paise": 10_000, "always_approve": ["cancel_order"]}
    )
    small = {"amount_paise": 50_000}
    assert check(DEFAULT_RULES, DESK, "issue_refund", small, delivered(5), TODAY).decision == ALLOW
    assert (
        check(strict, DESK, "issue_refund", small, delivered(5), TODAY).rule == "over_refund_limit"
    )
    facts = OrderFacts("processing", None, 1)
    cancel = check(strict, "orders.cancellations", "cancel_order", {}, facts, TODAY)
    assert (cancel.decision, cancel.rule) == (NEEDS, "always_approve")


def test_which_carrier_problems_allow_an_instant_refund_is_a_rule() -> None:
    only_damaged = DEFAULT_RULES.model_copy(update={"instant_refund_reasons": ["damaged"]})
    lost = delivered(5, carrier="lost")
    args = {"amount_paise": 100}
    assert check(DEFAULT_RULES, DESK, "issue_refund", args, lost, TODAY).decision == ALLOW
    assert check(only_damaged, DESK, "issue_refund", args, lost, TODAY).rule == (
        "no_recorded_reason"
    )


def test_rules_saved_before_the_reason_rule_get_its_default() -> None:
    saved = DEFAULT_RULES.model_dump(exclude={"instant_refund_reasons"})
    assert PolicyRules.model_validate(saved).instant_refund_reasons == ["damaged", "lost"]


def test_no_rules_allow_nothing() -> None:
    assert check(NO_RULES, "orders.tracking", "lookup_order", {}, None, TODAY).decision == DENY


def test_rules_refuse_unknown_keys_and_negative_numbers() -> None:
    good = DEFAULT_RULES.model_dump()
    with pytest.raises(ValidationError):
        PolicyRules.model_validate(good | {"refund_limit": 5})  # a typo is an error
    with pytest.raises(ValidationError):
        PolicyRules.model_validate(good | {"refund_window_days": -1})


def test_default_rules_match_the_workers() -> None:
    """Every worker may use exactly the tools it is given, and nothing else is listed."""
    expected = {
        f"{name}.{worker}": sorted(setup.tool_names)
        for name, department in DEPARTMENTS.items()
        for worker, setup in department.workers.items()
    }
    workers = {k: sorted(v) for k, v in DEFAULT_RULES.tools_by_agent.items() if k != "assistant"}
    assert workers == expected


def test_the_seed_migration_wrote_the_default_rules() -> None:
    """The migration keeps its own copy (data migrations don't import app code); today
    both say the same."""
    import importlib.util
    from pathlib import Path

    path = next(Path("migrations/versions").glob("*_policies.py"))
    spec = importlib.util.spec_from_file_location("policies_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert PolicyRules.model_validate(module.DEMO_STORE_RULES) == DEFAULT_RULES


def test_the_single_agent_is_offered_only_read_tools() -> None:
    tools = make_tools(fake_store())
    assert list(allowed_tools(DEFAULT_RULES, "assistant", tools)) == [
        "lookup_order", "track_shipment", "get_payments", "search_policy",
    ]  # fmt: skip
    assert allowed_tools(DEFAULT_RULES, "nobody", tools) == {}


# --- run_tool(): the one gate ------------------------------------------------------------


class Args(BaseModel):
    order_number: str


class Spy:
    """A tool that records whether it ran."""

    def __init__(self) -> None:
        self.ran = 0

    async def __call__(self, args: Args) -> dict[str, Any]:
        self.ran += 1
        return {"done": args.order_number}


class FixedPolicy:
    """Always gives the same decision, or raises; records every call. `person` is what a
    person decides when one is asked (Step 6.2): None means the run can't pause."""

    def __init__(
        self,
        result: PolicyResult | Exception,
        person: ApprovalDecision | BaseException | None = None,
    ):
        self.result = result
        self.person = person
        self.asked: list[tuple[str, str]] = []
        self.asked_person: list[ApprovalRequest] = []
        self.records: list[ToolCallRecord] = []

    async def decide(self, agent: str, tool: str, args: BaseModel) -> PolicyResult:
        self.asked.append((agent, tool))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def ask_person(self, request: ApprovalRequest) -> ApprovalDecision | None:
        self.asked_person.append(request)
        if isinstance(self.person, BaseException):
            raise self.person
        return self.person

    async def record(self, call: ToolCallRecord) -> None:
        self.records.append(call)


def spy_tools(spy: Spy) -> dict[str, Tool]:
    return {"poke": Tool({"type": "function", "name": "poke"}, Args, spy)}


async def poke(policy: FixedPolicy, spy: Spy) -> tuple[ToolRun, dict[str, Any]]:
    request = ToolRequest("call_1", "poke", json.dumps({"order_number": "ORD-1"}))
    run = await run_tool(spy_tools(spy), request, agent="some.worker", policy=policy)
    return run, json.loads(run.output)


async def test_an_allowed_tool_runs_and_is_recorded() -> None:
    spy, policy = Spy(), FixedPolicy(PolicyResult(ALLOW, "ok_rule", "Fine."))
    run, output = await poke(policy, spy)
    assert spy.ran == 1 and run.ok and output == {"done": "ORD-1"}
    assert (run.decision, run.rule) == ("allow", "ok_rule")
    assert policy.asked == [("some.worker", "poke")]  # who asks comes from our code
    [record] = policy.records
    assert (record.agent, record.tool, record.decision, record.status) == (
        "some.worker",
        "poke",
        ALLOW,
        "executed",
    )
    assert record.arguments == {"order_number": "ORD-1"}
    assert record.result == {"done": "ORD-1"}
    assert record.started_at <= record.finished_at


@pytest.mark.parametrize(
    ("result", "error", "rule"),
    [
        (PolicyResult(DENY, "not_your_tool", "No."), "policy_denied", "not_your_tool"),
        (PolicyResult(NEEDS, "over_refund_limit", "Big."), "needs_approval", "over_refund_limit"),
        (RuntimeError("rules table on fire"), "policy_denied", "policy_failed"),  # fail closed
    ],
)
async def test_a_refused_tool_never_runs(
    result: PolicyResult | Exception, error: str, rule: str
) -> None:
    spy, policy = Spy(), FixedPolicy(result)
    run, output = await poke(policy, spy)
    assert spy.ran == 0
    assert not run.ok
    assert (output["error"], run.rule) == (error, rule)
    assert "rule" not in output  # rule names are for the audit, not the customer
    assert "rules table on fire" not in run.output  # internals stay in the log
    [record] = policy.records
    assert (record.status, record.rule) == ("rejected", rule)


async def test_needs_approval_tells_the_model_nothing_happened_yet() -> None:
    _, output = await poke(FixedPolicy(PolicyResult(NEEDS, "r", "Big.")), Spy())
    assert "Nothing has been done yet" in output["message"]
    assert "colleague" in output["message"]


# --- run_tool() and a person's decision (Step 6.2) ----------------------------------------

BIG = PolicyResult(NEEDS, "over_refund_limit", "Big.")


async def test_needs_approval_asks_a_person_with_what_the_policy_saw() -> None:
    policy = FixedPolicy(BIG, ApprovalDecision(action="approve"))
    await poke(policy, Spy())
    [request] = policy.asked_person
    assert (request.agent, request.tool, request.call_id) == ("some.worker", "poke", "call_1")
    assert (request.arguments, request.rule, request.reason) == (
        {"order_number": "ORD-1"},
        "over_refund_limit",
        "Big.",
    )
    assert request.subject == "ORD-1"


async def test_approved_runs_the_tool_and_records_who_decided() -> None:
    approval = uuid.uuid4()
    spy = Spy()
    policy = FixedPolicy(BIG, ApprovalDecision(action="approve", approval_id=approval))
    run, output = await poke(policy, spy)
    assert spy.ran == 1 and run.ok and output == {"done": "ORD-1"}
    assert (run.decision, run.approval) == ("needs_approval", "approve")
    [record] = policy.records
    assert (record.decision, record.status, record.approval_id) == (NEEDS, "executed", approval)


async def test_edited_runs_the_tool_with_the_persons_arguments() -> None:
    spy = Spy()
    edit = ApprovalDecision(action="edit", arguments={"order_number": "ORD-2"})
    run, output = await poke(FixedPolicy(BIG, edit), spy)
    assert output == {"done": "ORD-2"}
    assert run.approval == "edit"


async def test_edited_arguments_that_dont_fit_the_tool_run_nothing() -> None:
    spy = Spy()
    edit = ApprovalDecision(action="edit", arguments={"order_number": 5, "extra": 1})
    _, output = await poke(FixedPolicy(BIG, edit), spy)
    assert spy.ran == 0 and output["error"] == "rejected_by_staff"


async def test_rejected_runs_nothing_and_passes_the_note_on() -> None:
    spy = Spy()
    reject = ApprovalDecision(action="reject", note="Courier claim first.")
    policy = FixedPolicy(BIG, reject)
    run, output = await poke(policy, spy)
    assert spy.ran == 0 and not run.ok
    assert output["error"] == "rejected_by_staff"
    assert "Courier claim first." in output["message"]
    assert "rule" not in output
    [record] = policy.records
    assert (record.decision, record.status) == (NEEDS, "rejected")


async def test_no_person_to_ask_tells_the_model_a_colleague_will_review() -> None:
    _, output = await poke(FixedPolicy(BIG, None), Spy())
    assert output["error"] == "needs_approval"


async def test_failing_to_ask_a_person_denies() -> None:
    spy, policy = Spy(), FixedPolicy(BIG, RuntimeError("approvals table on fire"))
    run, output = await poke(policy, spy)
    assert spy.ran == 0
    assert (output["error"], run.decision, run.rule) == ("policy_denied", "deny", "approval_failed")
    assert "on fire" not in run.output


async def test_the_pause_itself_is_not_caught() -> None:
    policy = FixedPolicy(BIG, GraphInterrupt())
    with pytest.raises(GraphInterrupt):
        await poke(policy, Spy())
    assert policy.records == []  # nothing recorded while waiting


async def test_allowed_and_denied_calls_never_ask_a_person() -> None:
    allowed = FixedPolicy(PolicyResult(ALLOW, "r", "Fine."), ApprovalDecision(action="approve"))
    denied = FixedPolicy(PolicyResult(DENY, "r", "No."), ApprovalDecision(action="approve"))
    spy = Spy()
    await poke(allowed, spy)
    _, output = await poke(denied, spy)
    assert allowed.asked_person == denied.asked_person == []
    assert spy.ran == 1 and output["error"] == "policy_denied"


async def test_unknown_tools_and_bad_arguments_never_reach_the_policy() -> None:
    spy, policy = Spy(), FixedPolicy(PolicyResult(ALLOW, "r", "Fine."))
    unknown = await run_tool(
        spy_tools(spy), ToolRequest("c", "nope", "{}"), agent="a", policy=policy
    )
    bad = await run_tool(spy_tools(spy), ToolRequest("c", "poke", "{}"), agent="a", policy=policy)
    assert json.loads(unknown.output)["error"] == "unknown_tool"
    assert json.loads(bad.output)["error"] == "invalid_arguments"
    assert (unknown.decision, bad.decision) == ("", "")
    assert policy.asked == [] and spy.ran == 0


# --- StorePolicy: facts from the store, not from the model --------------------------------


async def decide(tool: str, agent: str, args: BaseModel, **kwargs: Any) -> PolicyResult:
    return await fake_policy(**kwargs).decide(agent, tool, args)


def refund_args(number: str, rupees: str | None) -> RefundArgs:
    return RefundArgs.model_validate(
        {"order_number": number, "amount_rupees": rupees, "reason": "Damaged"}
    )


async def test_a_small_refund_on_a_damaged_delivery_is_allowed() -> None:
    # ORD-10008: delivered 2 days ago, the carrier marked it damaged, ₹1,248 refundable.
    result = await decide("issue_refund", DESK, refund_args("ord-10008", "500"))
    assert result.rule == "within_refund_rules"


async def test_a_refund_with_no_recorded_reason_waits_for_a_person() -> None:
    """Step 8.2: ORD-10001 arrived fine. "It's damaged" is only the model's word; the store
    shows no problem, so a person checks (usually after the return)."""
    result = await decide("issue_refund", DESK, refund_args("ORD-10001", "500"))
    assert (result.decision, result.rule) == (NEEDS, "no_recorded_reason")


async def test_cancelling_a_cancelled_order_is_refused() -> None:
    facts = OrderFacts("cancelled", None, 0)
    result = check(DEFAULT_RULES, "orders.cancellations", "cancel_order", {}, facts, TODAY)
    assert (result.decision, result.rule) == (DENY, "already_cancelled")


async def test_the_store_decides_the_facts_whatever_the_model_claims() -> None:
    # ORD-10009 is lost, never delivered: a person decides, whatever the reason says.
    args = RefundArgs.model_validate(
        {"order_number": "ORD-10009", "amount_rupees": 10, "reason": "Delivered yesterday"}
    )
    assert (await decide("issue_refund", DESK, args)).rule == "not_delivered"
    # ORD-10006 was refunded in full already.
    assert (await decide("issue_refund", DESK, refund_args("ORD-10006", None))).rule == (
        "nothing_to_refund"
    )


async def test_a_lower_limit_for_a_tenant_needs_approval() -> None:
    rules = DEFAULT_RULES.model_copy(update={"refund_auto_limit_paise": 100_000})  # ₹1,000
    result = await decide("issue_refund", DESK, refund_args("ORD-10001", None), rules=rules)
    assert (result.decision, result.rule) == (NEEDS, "over_refund_limit")


@pytest.mark.parametrize(
    "handler",
    [
        lambda _: error(503, "down", "Down"),  # store unavailable
        store_handler(),  # unknown order (below)
    ],
)
async def test_no_facts_means_no_action(handler: Any) -> None:
    result = await decide("issue_refund", DESK, refund_args("ORD-99999", "10"), handler=handler)
    assert (result.decision, result.rule) == (DENY, "facts_unavailable")


async def test_an_agent_that_may_not_act_learns_nothing_from_the_store() -> None:
    requests: list[httpx2.Request] = []
    result = await decide(
        "issue_refund", "billing.refunds", refund_args("ORD-10001", "10"), handler=store_handler(requests)
    )  # fmt: skip
    assert result.rule == "not_your_tool"
    assert requests == []


async def test_read_tools_need_no_facts() -> None:
    requests: list[httpx2.Request] = []
    args = RefundArgs.model_validate(
        {"order_number": "ORD-10001", "amount_rupees": None, "reason": "x"}
    )
    result = await decide("lookup_order", "orders.tracking", args, handler=store_handler(requests))
    assert result.decision == ALLOW and requests == []


async def test_a_failing_recorder_doesnt_stop_the_conversation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def broken(call: ToolCallRecord) -> None:
        raise RuntimeError("db down")

    policy = fake_policy(recorder=broken)
    request = ToolRequest("c", "lookup_order", json.dumps({"order_number": "ORD-10001"}))
    run = await run_tool(make_tools(fake_store()), request, agent="orders.tracking", policy=policy)
    assert run.ok
    assert "Couldn't record the lookup_order call" in caplog.text


# --- End to end: the real tools over the fake store ---------------------------------------


async def act(
    agent: str, name: str, args: dict[str, Any], requests: list[httpx2.Request], **kwargs: Any
) -> tuple[dict[str, Any], str]:
    """The tool's output for the model, and the rule that decided (for the audit)."""
    handler = store_handler(requests)
    tools = make_tools(fake_store(handler), run_key="run-1")
    records: list[ToolCallRecord] = []

    async def record(call: ToolCallRecord) -> None:
        records.append(call)

    policy = fake_policy(handler, recorder=record, **kwargs)
    run = await run_tool(
        tools, ToolRequest("c", name, json.dumps(args)), agent=agent, policy=policy
    )
    assert len(records) == 1  # every call that reached the policy is recorded
    output: dict[str, Any] = json.loads(run.output)
    return output, run.rule


def posts(requests: list[httpx2.Request]) -> list[httpx2.Request]:
    return [r for r in requests if r.method == "POST"]


async def test_an_allowed_refund_reaches_the_store_with_its_idempotency_key() -> None:
    requests: list[httpx2.Request] = []
    output, output_rule = await act(
        DESK,
        "issue_refund",
        {"order_number": "ORD-10008", "amount_rupees": 549.5, "reason": "Damaged mat"},
        requests,
    )
    assert (output["refunded"], output_rule) == ("₹549.50", "within_refund_rules")
    [post] = posts(requests)
    assert post.headers["Idempotency-Key"] == "run-1:ORD-10008"
    assert json.loads(post.content) == {"amount_paise": 54950, "reason": "Damaged mat"}


async def test_a_refund_over_the_limit_never_reaches_the_store() -> None:
    requests: list[httpx2.Request] = []
    rules = DEFAULT_RULES.model_copy(update={"refund_auto_limit_paise": 50_000})
    output, output_rule = await act(
        DESK,
        "issue_refund",
        {"order_number": "ORD-10001", "amount_rupees": 1000, "reason": "Damaged"},
        requests,
        rules=rules,
    )
    assert (output["error"], output_rule) == ("needs_approval", "over_refund_limit")
    assert posts(requests) == []


async def test_a_worker_calling_a_tool_it_doesnt_own_is_denied() -> None:
    """Even when the tool is in its hands by mistake: the policy, not the tool list, decides."""
    requests: list[httpx2.Request] = []
    output, output_rule = await act(
        "billing.payments",
        "issue_refund",
        {"order_number": "ORD-10001", "amount_rupees": 10, "reason": "x"},
        requests,
    )
    assert (output["error"], output_rule) == ("policy_denied", "not_your_tool")
    assert posts(requests) == []


async def test_cancelling_before_and_after_shipping() -> None:
    requests: list[httpx2.Request] = []
    ok, ok_rule = await act(
        "orders.cancellations", "cancel_order", {"order_number": "ORD-10003"}, requests
    )
    assert ok == {"order_number": "ORD-10003", "status": "cancelled", "refunded": "₹3,499.50"}
    assert ok_rule == "not_shipped"
    late, late_rule = await act(
        "orders.cancellations", "cancel_order", {"order_number": "ORD-10002"}, requests
    )
    assert (late["error"], late_rule) == ("policy_denied", "already_shipped")
    assert [r.url.path for r in posts(requests)] == ["/orders/ORD-10003/cancel"]


def test_refund_amounts_are_converted_by_code() -> None:
    assert refund_args("ORD-1", "549.5").amount_paise == 54950
    assert refund_args("ORD-1", None).amount_paise is None
    with pytest.raises(ValidationError):
        refund_args("ORD-1", "1.005")  # no fractions of a paisa
    with pytest.raises(ValidationError):
        refund_args("ORD-1", "0")


async def test_facts_use_the_indian_day_of_the_last_delivery() -> None:
    """store-api's times are UTC; 20:00 UTC is already the next day in India."""
    data = store_handler()

    def late_evening(request: httpx2.Request) -> httpx2.Response:
        response = data(request)
        if request.url.path.endswith("/shipments"):
            body = json.loads(response.content)
            body["shipments"][0]["delivered_at"] = "2026-11-27T20:00:00+00:00"
            return httpx2.Response(200, json=body)
        return response

    facts = await order_facts(fake_store(late_evening), "ORD-10001")
    assert facts == OrderFacts("delivered", date(2026, 11, 28), 154_700, frozenset({"delivered"}))

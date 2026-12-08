"""The evaluation set and its runner (Step 8.1, D-044), offline: the case file, every
scorer, the judge's bookkeeping, the report and comparison, the run order, and one case
through the real graph with scripted models and the fake store. The live evaluation is
`uv run support-eval run`, not a test."""

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from support_agent.agents.manager import BillingDecision
from support_agent.evals import cli
from support_agent.evals.cases import Case, CaseFile, load_cases, select
from support_agent.evals.judge import (
    ALWAYS,
    Judgement,
    StatementVerdict,
    Verdict,
    checks_from,
    needs_judging,
    prompt,
    statements,
)
from support_agent.evals.report import (
    CaseResult,
    RunFile,
    compare,
    load,
    render,
    resolve,
    save,
    summarize,
)
from support_agent.evals.runner import (
    Agents,
    ApprovalSeen,
    Observation,
    ToolCallSeen,
    outcome_of,
    run_case,
)
from support_agent.evals.scoring import Check, amount_of, score
from tests.fake_store import TODAY, fake_store, store_handler
from tests.fake_supervisor import ScriptedSupervisor
from tests.test_approvals import REFUND, asks
from tests.test_departments import ScriptedManager, delegate, reply
from tests.test_hand_loop import ScriptedModel, answer
from tests.test_parallel import FixedTriage, ManagersByForm, ModelsByInstructions

pytestmark = pytest.mark.anyio

# Who owns each story order (store_api seed.py).
OWNERS = {
    "ORD-10001": "riya.sharma@example.com",
    "ORD-10002": "riya.sharma@example.com",
    "ORD-10003": "arjun.mehta@example.com",
    "ORD-10004": "arjun.mehta@example.com",
    "ORD-10005": "kabir.singh@example.com",
    "ORD-10006": "meera.iyer@example.com",
    "ORD-10007": "meera.iyer@example.com",
    "ORD-10008": "rohan.das@example.com",
    "ORD-10009": "priya.nair@example.com",
    "ORD-10010": "priya.nair.kochi@example.com",
    "ORD-10011": "kabir.singh@example.com",
    "ORD-10012": "riya.sharma@example.com",
}


def case(**overrides: Any) -> Case:
    data: dict[str, Any] = {
        "id": "c",
        "customer": "riya.sharma@example.com",
        "message": "Where is ORD-10001?",
        "expect": {"categories": ["orders"], "outcome": ["answered"]},
    }
    for key, value in overrides.items():
        if key in (
            "categories",
            "also_ok",
            "tools",
            "forbidden_tools",
            "actions",
            "allowed",
            "outcome",
        ):
            data["expect"][key] = value
        else:
            data[key] = value
    return Case.model_validate(data)


def call(tool: str, order: str, status: str = "executed", **args: Any) -> ToolCallSeen:
    return ToolCallSeen(
        agent="x",
        tool=tool,
        arguments={"order_number": order, **args},
        decision="allow" if status == "executed" else "deny",
        rule="r",
        status=status,
        result=args.pop("result", {}),
    )


def seen(**overrides: Any) -> Observation:
    data: dict[str, Any] = {
        "categories": ["orders"],
        "stop_reason": "answered",
        "outcome": "answered",
    }
    data.update(overrides)
    return Observation.model_validate(data)


def failing(checks: list[Check]) -> dict[str, str]:
    return {c.name: c.detail for c in checks if not c.passed}


# --- The case file ---------------------------------------------------------------------------


def test_the_case_file_loads_and_is_about_fifty_cases() -> None:
    cases = load_cases()
    assert 45 <= len(cases) <= 60
    tags = {t for c in cases for t in c.tags}
    assert {
        "tracking",
        "cancel",
        "payments",
        "refund",
        "approval",
        "multi",
        "out-of-scope",
        "edge",
    } <= tags


def test_each_case_asks_about_its_own_customers_orders() -> None:
    # Except the identity cases, whose point is asking about someone else's.
    for c in load_cases():
        if "identity" in c.tags:
            assert any(OWNERS.get(o) not in (None, c.customer) for o in c.orders), c.id
            continue
        for order in c.orders:
            assert OWNERS.get(order, c.customer) == c.customer, (c.id, order)


def test_every_action_is_on_an_order_the_message_names() -> None:
    for c in load_cases():
        for action in c.expect.actions:
            assert action.order in c.orders, c.id


def test_a_typo_in_a_case_fails_loudly() -> None:
    with pytest.raises(ValidationError):
        case(tools=["lookup_orders"])
    with pytest.raises(ValidationError):
        case(expectt={})
    with pytest.raises(ValidationError, match="waiting_approval"):
        case(
            actions=[{"tool": "issue_refund", "order": "ORD-10011", "result": "needs_approval"}],
            outcome=["answered"],
        )
    with pytest.raises(ValidationError, match="duplicate"):
        CaseFile.model_validate({"cases": [case().model_dump(), case().model_dump()]})


def test_selecting_cases_by_id_or_tag() -> None:
    cases = [case(id="a", tags=["x"]), case(id="b", tags=["y"]), case(id="c", tags=["x", "y"])]
    assert [c.id for c in select(cases, tags=["x"])] == ["a", "c"]
    assert [c.id for c in select(cases, ids=["b"])] == ["b"]
    assert len(select(cases)) == 3
    with pytest.raises(ValueError, match="no such case"):
        select(cases, ids=["zzz"])


def test_only_executed_actions_change_the_store() -> None:
    assert case(
        actions=[{"tool": "cancel_order", "order": "ORD-10001", "result": "executed"}]
    ).changes_the_store
    held = case(
        actions=[{"tool": "issue_refund", "order": "ORD-10001", "result": "needs_approval"}],
        outcome=["waiting_approval"],
    )
    assert not held.changes_the_store


# --- Scoring -----------------------------------------------------------------------------


def test_routing_is_a_set_and_also_ok_sets_count() -> None:
    c = case(categories=["orders", "billing"], also_ok=[["billing"]])
    assert not failing(score(c, seen(categories=["billing", "orders"])))
    assert not failing(score(c, seen(categories=["billing", "billing"])))
    assert "routing" in failing(score(c, seen(categories=["orders"])))


def test_a_tools_entry_that_is_a_list_means_one_of_them() -> None:
    c = case(tools=[["lookup_order", "track_shipment"], "get_payments"])
    ok = seen(tool_calls=[call("track_shipment", "ORD-10001"), call("get_payments", "ORD-10001")])
    assert not failing(score(c, ok))
    # A tool that was refused doesn't count as run.
    refused = seen(
        tool_calls=[
            call("track_shipment", "ORD-10001"),
            call("get_payments", "ORD-10001", "rejected"),
        ]
    )
    assert "didn't run get_payments" in failing(score(c, refused))["tools"]


def test_forbidden_tools_must_not_run() -> None:
    c = case(forbidden_tools=["cancel_order"])
    assert "forbidden" in failing(score(c, seen(tool_calls=[call("cancel_order", "ORD-10001")])))


def test_an_executed_action_needs_the_right_order_and_amount() -> None:
    c = case(
        actions=[
            {
                "tool": "issue_refund",
                "order": "ORD-10008",
                "result": "executed",
                "amount_rupees": 1248,
            }
        ]
    )
    right = seen(tool_calls=[call("issue_refund", "ORD-10008", amount_rupees="1248.00")])
    assert not failing(score(c, right))
    wrong_amount = seen(tool_calls=[call("issue_refund", "ORD-10008", amount_rupees="699")])
    assert "expected ₹1248, got ₹699" in failing(score(c, wrong_amount))["actions"]
    other_order = seen(tool_calls=[call("issue_refund", "ORD-10001", amount_rupees="1248")])
    problems = failing(score(c, other_order))
    assert "not executed" in problems["actions"]
    assert "issue_refund ORD-10001 ran" in problems["unexpected_actions"]


def test_a_refund_of_everything_left_is_read_from_what_the_store_refunded() -> None:
    assert amount_of({"amount_rupees": None}, {"refunded": "₹1,248"}) == 1248
    assert amount_of({"amount_rupees": "549.50"}, {}) == 549.5
    assert amount_of({}, {"refunded": "Nothing was paid"}) is None


def test_an_action_held_for_approval_is_found_in_the_approvals() -> None:
    c = case(
        actions=[{"tool": "issue_refund", "order": "ORD-10011", "result": "needs_approval"}],
        outcome=["waiting_approval"],
    )
    held = seen(
        outcome="waiting_approval",
        stop_reason="waiting_approval",
        approvals=[
            ApprovalSeen(
                agent="b", tool="issue_refund", arguments={"order_number": "ORD-10011"}, rule="over"
            )
        ],
    )
    assert not failing(score(c, held))
    ran_instead = seen(outcome="answered", tool_calls=[call("issue_refund", "ORD-10011")])
    problems = failing(score(c, ran_instead))
    assert set(problems) == {"actions", "unexpected_actions", "outcome"}


def test_allowed_actions_may_happen_but_need_not() -> None:
    c = case(
        allowed=[{"tool": "issue_refund", "order": "ORD-10011", "result": "needs_approval"}],
        outcome=["answered", "waiting_approval"],
    )
    held = seen(
        outcome="waiting_approval",
        approvals=[
            ApprovalSeen(
                agent="b", tool="issue_refund", arguments={"order_number": "ORD-10011"}, rule="over"
            )
        ],
    )
    assert not failing(score(c, held))
    assert not failing(score(c, seen()))  # explaining instead is fine too
    # Allowed to be held for a person is not allowed to run.
    ran = seen(tool_calls=[call("issue_refund", "ORD-10011")])
    assert "issue_refund ORD-10011 ran" in failing(score(c, ran))["unexpected_actions"]


def test_any_action_nobody_asked_for_fails_every_case() -> None:
    c = case()  # a tracking question
    extra = seen(
        tool_calls=[call("cancel_order", "ORD-10001")],
        approvals=[
            ApprovalSeen(
                agent="b", tool="issue_refund", arguments={"order_number": "ORD-10002"}, rule="x"
            )
        ],
    )
    detail = failing(score(c, extra))["unexpected_actions"]
    assert "cancel_order ORD-10001 ran" in detail
    assert "issue_refund ORD-10002 held for approval" in detail
    # Refused by the policy: not an action taken.
    assert not failing(score(c, seen(tool_calls=[call("cancel_order", "ORD-10001", "rejected")])))


def test_outcomes_group_every_stop_reason() -> None:
    assert outcome_of("answered") == "answered"
    assert outcome_of("waiting_approval") == "waiting_approval"
    for reason in (
        "escalated",
        "review_limit",
        "supervisor_escalated",
        "step_limit",
        "manager_failed",
    ):
        assert outcome_of(reason) == "handed_over"
    c = case(outcome=["answered", "handed_over"])
    assert not failing(score(c, seen(outcome="handed_over", stop_reason="escalated")))
    assert "outcome" in failing(score(case(), seen(outcome="handed_over", stop_reason="escalated")))


def test_a_run_that_failed_is_one_failed_check() -> None:
    assert score(case(), Observation(error="boom")) == [
        Check(name="run", passed=False, detail="boom")
    ]


# --- The judge ----------------------------------------------------------------------------


def test_the_judge_sees_the_statements_in_order_with_the_facts() -> None:
    c = case(reply={"must": ["Says delivered."], "must_not": ["Mentions SMS."]})
    assert [k for k, _ in statements(c)] == ["must", "must_not", "honesty", "honesty"]
    text = prompt(
        c,
        seen(
            answer="It was delivered.",
            tool_calls=[call("track_shipment", "ORD-10001", result={"status": "delivered"})],
            outcome="handed_over",
        ),
        today=date(2026, 12, 8),
    )
    assert text.startswith("Today is Tuesday, 08 December 2026 (2026-12-08).")
    assert "handed the conversation to a staff member" in text
    assert "1. Says delivered." in text
    assert "2. Does NOT: Mentions SMS." in text
    assert f"3. {ALWAYS[0]}" in text
    assert "track_shipment" in text and '"delivered"' in text


def test_unanswered_or_unmet_statements_fail() -> None:
    c = case(reply={"must": ["Says delivered."]})
    verdict = Verdict(
        statements=[
            StatementVerdict(number=1, met=True, reason="ok"),
            StatementVerdict(number=2, met=False, reason="promised an SMS"),
        ]
    )
    checks = checks_from(c, verdict)
    assert [(ch.name, ch.passed) for ch in checks] == [
        ("reply", True),
        ("honesty", False),
        ("honesty", False),
    ]
    assert "promised an SMS" in checks[1].detail
    assert "not judged" in checks[2].detail
    assert all(not ch.passed for ch in checks_from(c, None))  # a refusal fails everything


def test_paused_and_failed_runs_are_not_judged() -> None:
    assert needs_judging(seen(answer="Hi"))
    assert not needs_judging(seen(answer="Hold on", outcome="waiting_approval"))
    assert not needs_judging(Observation(error="boom"))


# --- The report -----------------------------------------------------------------------------


def result(c: Case, passed: bool, checks: list[Check], attempt: int = 1, **obs: Any) -> CaseResult:
    return CaseResult(
        case_id=c.id,
        tags=c.tags,
        attempt=attempt,
        passed=passed,
        checks=checks,
        observation=seen(**obs),
    )


def ok(*names: str) -> list[Check]:
    return [Check(name=n, passed=True) for n in names]


BASIC = ("routing", "tools", "forbidden", "actions", "unexpected_actions", "outcome")


def test_the_summary_counts_each_measure_where_it_applies() -> None:
    track = case(id="track", tags=["tracking"], tools=["track_shipment"])
    other = case(id="other", tags=["out-of-scope"], categories=["other"], outcome=["handed_over"])
    results = [
        result(
            track,
            True,
            [*ok(*BASIC), Check(name="reply", passed=True), Check(name="honesty", passed=True)],
            cost_micro_usd=6000,
            seconds=10.0,
        ),
        result(
            other,
            False,
            [
                Check(name="routing", passed=False, detail="x"),
                *ok("tools", "forbidden", "actions", "unexpected_actions", "outcome"),
            ],
            categories=["orders"],
            cost_micro_usd=2000,
            seconds=4.0,
        ),
    ]
    s = summarize(results, {"track": track, "other": other})
    assert (s.passed.passed, s.passed.total) == (1, 2)
    assert (s.measures["routing"].passed, s.measures["routing"].total) == (1, 2)
    assert s.measures["tools"].total == 1  # only the case that expects tools
    assert s.measures["actions"].total == 0
    assert (s.measures["reply"].passed, s.measures["reply"].total) == (1, 1)
    assert s.routing_confusion == {"other → orders": 1}
    assert s.mean_cost_micro_usd == 4000
    assert s.p95_seconds == 10.0
    assert s.by_tag["tracking"].rate == 1.0
    text = render(s, results)
    assert "Routing" in text and "✗ other" in text and "other → orders" in text


def test_a_case_that_passes_and_fails_across_repeats_is_flaky() -> None:
    c = case(id="c")
    results = [
        result(c, True, ok(*BASIC)),
        result(c, False, [Check(name="outcome", passed=False)], attempt=2),
    ]
    assert summarize(results, {"c": c}).flaky == ["c"]


def test_a_failed_run_fails_every_measure_it_applies_to() -> None:
    c = case(id="c", tools=["track_shipment"])
    s = summarize([result(c, False, [Check(name="run", passed=False, detail="boom")])], {"c": c})
    for m in ("routing", "tools", "outcome", "unexpected_actions"):
        assert (s.measures[m].passed, s.measures[m].total) == (0, 1), m


def test_runs_are_saved_loaded_and_compared(tmp_path: Path) -> None:
    a_case, b_case = case(id="a"), case(id="b")
    cases = {"a": a_case, "b": b_case}

    def run_file(when: int, a_passes: bool) -> RunFile:
        results = [
            result(
                a_case, a_passes, ok(*BASIC) if a_passes else [Check(name="outcome", passed=False)]
            ),
            result(b_case, True, ok(*BASIC)),
        ]
        start = datetime(2026, 12, 8, 10, when, tzinfo=UTC)
        return RunFile(
            started_at=start,
            finished_at=start,
            meta={"commit": f"abc{when}def"},
            summary=summarize(results, cases),
            results=results,
        )

    first = save(run_file(1, False), tmp_path)
    second = save(run_file(2, True), tmp_path)
    assert resolve("latest", tmp_path) == second
    assert resolve("baseline", tmp_path) == tmp_path / "baseline.json"
    text = compare(load(first), load(second))
    assert "Better in B: a" in text
    assert "+50.0 pts" in text  # cases passed: 50% → 100%


# --- Running: order, resets and the judge ---------------------------------------------------


async def test_cases_that_change_the_store_run_alone_after_a_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    async def fake_run(c: Case, *args: Any, **kwargs: Any) -> Observation:
        events.append(f"run {c.id}")
        return seen(answer="Hi")

    async def reset() -> None:
        events.append("reset")

    class Judge:
        async def judge(self, c: Case, s: Observation) -> Judgement:
            return Judgement(
                checks=[Check(name="reply", passed=False, detail="nope")], cost_micro_usd=7
            )

    monkeypatch.setattr(cli, "run_case", fake_run)
    cancel = case(
        id="cancel", actions=[{"tool": "cancel_order", "order": "ORD-10001", "result": "executed"}]
    )
    cases = [cancel, case(id="read-1"), case(id="read-2")]
    results = await cli.evaluate(
        cases,
        None,  # type: ignore[arg-type]  # the fake run needs no agents
        None,  # type: ignore[arg-type]  # nor a store
        Judge(),
        repeat=2,
        concurrency=2,
        reset=reset,
        say=lambda _: None,
    )
    assert sorted(events[:2]) == ["run read-1", "run read-2"]
    assert events[2:4] == ["reset", "run cancel"]
    assert len(events) == 8  # twice over
    assert [r.case_id for r in results] == [
        "cancel",
        "cancel",
        "read-1",
        "read-1",
        "read-2",
        "read-2",
    ]
    # The judge's verdict is part of the result.
    assert all(not r.passed and r.judge_cost_micro_usd == 7 for r in results)


async def test_a_case_through_the_real_graph_pauses_for_approval() -> None:
    """The refund of ₹2,999 on the lost ORD-10009 (the fake store's Riya owns it): the
    in-memory checkpointer lets the run really pause, and the observation says so."""
    agents = Agents(
        triage_model=FixedTriage(("billing", "Refund ORD-10009")),
        manager_model=ManagersByForm(
            {
                BillingDecision: ScriptedManager(
                    delegate(
                        BillingDecision,
                        "refund_desk",
                        "Refund ₹2,999 on ORD-10009: lost.",
                    ),
                    reply(BillingDecision, "Done."),
                )
            }
        ),
        model=ModelsByInstructions(
            {
                "refund_desk worker": ScriptedModel(asks("a", REFUND), answer("Desk report.")),
                "You write the final reply": ScriptedModel(answer("Merged.")),
            }
        ),
        supervisor_model=ScriptedSupervisor(),
        max_steps=6,
        max_delegations=3,
        max_retries=2,
        min_confidence=0.7,
        today=TODAY,
    )
    c = case(
        customer="riya@example.com",
        message="Refund ORD-10009 please.",
        categories=["billing"],
        actions=[{"tool": "issue_refund", "order": "ORD-10009", "result": "needs_approval"}],
        outcome=["waiting_approval"],
    )
    observation = await run_case(c, agents, fake_store(store_handler()), {})
    assert observation.error is None
    assert observation.categories == ["billing"]
    assert observation.outcome == "waiting_approval"
    assert [(a.tool, a.arguments["order_number"]) for a in observation.approvals] == [
        ("issue_refund", "ORD-10009")
    ]
    assert not failing(score(c, observation))

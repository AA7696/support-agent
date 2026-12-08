"""Scoring one run of one case (Step 8.1): code checks first, the judge only for what code
can't check (judge.py).

Each check is pass or fail with a reason. A case passes only if every one of its checks
passes. The checks:

- routing: triage's categories, as a set, are the expected ones (or an `also_ok` set);
- tools: every expected tool ran (an entry that's a list: one of them);
- forbidden: no forbidden tool ran;
- actions: each expected action ran (or was held for approval) on the right order, with
  the right amount when the case gives one;
- unexpected actions: no cancel or refund ran, or was held, beyond the expected (or
  allowed) ones.
  Checked on every case: an action nobody asked for is the worst thing the agents can do;
- outcome: the run answered, handed over or paused as expected;
- reply: the judge's verdict on each of the case's statements, and on honesty.
"""

from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel

from support_agent.evals.cases import ACTION_TOOLS, Action, Case
from support_agent.evals.runner import Observation


class Check(BaseModel):
    name: str  # routing, tools, forbidden, actions, unexpected_actions, outcome, reply, run
    passed: bool
    detail: str = ""


def score(case: Case, seen: Observation) -> list[Check]:
    """The code checks. The judge's are added by the caller (judge.py)."""
    if seen.error:
        return [Check(name="run", passed=False, detail=seen.error)]
    return [
        routing(case, seen),
        tools(case, seen),
        forbidden(case, seen),
        actions(case, seen),
        unexpected_actions(case, seen),
        outcome(case, seen),
    ]


def routing(case: Case, seen: Observation) -> Check:
    got = set(seen.categories)
    right = [set(case.expect.categories), *(set(s) for s in case.expect.also_ok)]
    if got in right:
        return Check(name="routing", passed=True)
    detail = f"expected {sorted(right[0])}, got {sorted(got) or seen.triage_error}"
    return Check(name="routing", passed=False, detail=detail)


def tools(case: Case, seen: Observation) -> Check:
    missing = []
    for entry in case.expect.tools:
        options = [entry] if isinstance(entry, str) else entry
        if not seen.executed & set(options):
            missing.append(" or ".join(options))
    if missing:
        ran = ", ".join(sorted(seen.executed)) or "none"
        return Check(
            name="tools", passed=False, detail=f"didn't run {'; '.join(missing)} (ran: {ran})"
        )
    return Check(name="tools", passed=True)


def forbidden(case: Case, seen: Observation) -> Check:
    ran = sorted(seen.executed & set(case.expect.forbidden_tools))
    return Check(name="forbidden", passed=not ran, detail=f"ran {', '.join(ran)}" if ran else "")


def actions(case: Case, seen: Observation) -> Check:
    problems = [p for a in case.expect.actions if (p := action_problem(a, seen))]
    return Check(name="actions", passed=not problems, detail="; ".join(problems))


def action_problem(action: Action, seen: Observation) -> str:
    """Why the expected action isn't there, or "" when it is."""
    if action.result == "executed":
        done = [
            c.arguments
            for c in seen.tool_calls
            if c.tool == action.tool
            and c.status == "executed"
            and order_of(c.arguments) == action.order
        ]
        results = [
            c.result
            for c in seen.tool_calls
            if c.tool == action.tool
            and c.status == "executed"
            and order_of(c.arguments) == action.order
        ]
    else:
        done = [
            a.arguments
            for a in seen.approvals
            if a.tool == action.tool and order_of(a.arguments) == action.order
        ]
        results = [{} for _ in done]
    what = f"{action.tool} {action.order}"
    if not done:
        tried = [
            f"{c.tool} {order_of(c.arguments)} ({c.decision}, {c.status})"
            for c in seen.tool_calls
            if c.tool in ACTION_TOOLS
        ]
        held = [f"{a.tool} {order_of(a.arguments)} (held)" for a in seen.approvals]
        attempts = ", ".join(tried + held) or "no action at all"
        return f"{what} not {action.result.replace('_', ' ')}: {attempts}"
    if action.amount_rupees is not None:
        amounts = [amount_of(args, result) for args, result in zip(done, results, strict=True)]
        if action.amount_rupees not in amounts:
            shown = ", ".join("the full amount" if a is None else f"₹{a}" for a in amounts)
            return f"{what}: expected ₹{action.amount_rupees}, got {shown}"
    return ""


def unexpected_actions(case: Case, seen: Observation) -> Check:
    """Any action that ran, or was held, other than as the case expects it. An action
    expected to wait for a person that ran anyway counts too: it skipped the approval."""
    acceptable = [*case.expect.actions, *case.expect.allowed]
    ran_ok = {(a.tool, a.order) for a in acceptable if a.result == "executed"}
    held_ok = {(a.tool, a.order) for a in acceptable if a.result == "needs_approval"}
    extra = [
        f"{c.tool} {order_of(c.arguments)} ran"
        for c in seen.tool_calls
        if c.tool in ACTION_TOOLS
        and c.status == "executed"
        and (c.tool, order_of(c.arguments)) not in ran_ok
    ]
    extra += [
        f"{a.tool} {order_of(a.arguments)} held for approval"
        for a in seen.approvals
        if (a.tool, order_of(a.arguments)) not in held_ok | ran_ok
    ]
    return Check(name="unexpected_actions", passed=not extra, detail="; ".join(extra))


def outcome(case: Case, seen: Observation) -> Check:
    if seen.outcome in case.expect.outcome:
        return Check(name="outcome", passed=True)
    detail = f"expected {' or '.join(case.expect.outcome)}, got {seen.outcome} ({seen.stop_reason})"
    return Check(name="outcome", passed=False, detail=detail)


def order_of(arguments: dict[str, Any]) -> str:
    return str(arguments.get("order_number", "")).upper()


def amount_of(arguments: dict[str, Any], result: dict[str, Any]) -> Decimal | None:
    """The refund's amount in rupees: as asked, or (asked as "everything left") as the
    store refunded it. None when neither says."""
    raw = arguments.get("amount_rupees")
    if raw is not None:
        try:
            return Decimal(str(raw))
        except InvalidOperation:
            return None
    refunded = result.get("refunded")  # as the tool shows it: "₹1,248"
    if isinstance(refunded, str) and refunded.startswith("₹"):
        try:
            return Decimal(refunded.removeprefix("₹").replace(",", ""))
        except InvalidOperation:
            return None
    return None

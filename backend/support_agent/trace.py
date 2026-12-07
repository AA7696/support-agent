"""A run's result as a tree of spans, with cost (Step 7.2, D-042).

The worker calls `build_trace()` when it saves a run and writes the spans to
`trace_spans`; the trace view draws them as a waterfall. The tree:

    run
    ├── triage                         model call
    ├── billing                        layer: one department (one per round)
    │   ├── manager                    model call
    │   ├── refund_desk                layer: one worker
    │   │   ├── model call 1           model call
    │   │   │   └── issue_refund       tool call: the policy's decision, arguments, result
    │   │   └── model call 2
    │   └── manager
    ├── merge                          model call (only when replies had to be combined)
    └── supervisor                     model call, one per review

Model calls carry their time, tokens and cost; layers and the run add up their children
and span from the first child's start to the last one's end.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from support_agent.agents.calls import CallInfo
from support_agent.agents.hand_loop import AgentResult, DepartmentResult, Step, ToolRun
from support_agent.config import ModelPrice

MAX_TEXT = 2000  # characters of free text (a reply, a tool's output) kept per span


@dataclass
class Span:
    kind: str  # "run", "layer", "model" or "tool"
    name: str
    agent: str = ""
    started_at: float = 0.0  # Unix seconds; 0: not measured
    seconds: float = 0.0
    model: str | None = None
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    cost_micro_usd: int = 0
    details: dict[str, Any] = field(default_factory=dict)
    children: list["Span"] = field(default_factory=list)

    @property
    def ended_at(self) -> float:
        return self.started_at + self.seconds

    def walk(self) -> list[tuple["Span", "Span | None", int]]:
        """Every span with its parent and its position among its siblings, parents first."""
        out: list[tuple[Span, Span | None, int]] = [(self, None, 0)]
        stack = [self]
        while stack:
            parent = stack.pop(0)
            for i, child in enumerate(parent.children):
                out.append((child, parent, i))
                stack.append(child)
        return out


def cost_micro_usd(
    prices: Mapping[str, ModelPrice], model: str, input_tokens: int, cached: int, output: int
) -> int | None:
    """What the call cost in millionths of a dollar, or None for a model with no price.
    A price per million tokens is the same number of micro-dollars per token."""
    price = prices.get(model)
    if price is None:
        return None
    cached = min(cached, input_tokens)
    total = (
        (input_tokens - cached) * price.input + cached * price.cached_input + output * price.output
    )
    return round(total)


def model_span(
    name: str,
    agent: str,
    call: CallInfo,
    input_tokens: int,
    output_tokens: int,
    prices: Mapping[str, ModelPrice],
    details: dict[str, Any],
) -> Span:
    cost = cost_micro_usd(prices, call.model, input_tokens, call.cached_tokens, output_tokens)
    if cost is None and call.model:
        details = {**details, "price_unknown": True}
    return Span(
        kind="model",
        name=name,
        agent=agent,
        started_at=call.started_at,
        seconds=call.seconds,
        model=call.model or None,
        input_tokens=input_tokens,
        cached_tokens=call.cached_tokens,
        output_tokens=output_tokens,
        cost_micro_usd=cost or 0,
        details=details,
    )


def _json_or_text(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text[:MAX_TEXT]


def tool_span(run: ToolRun, agent: str) -> Span:
    output = run.output if len(run.output) <= MAX_TEXT else run.output[:MAX_TEXT] + "…"
    return Span(
        kind="tool",
        name=run.name,
        agent=agent,
        started_at=run.started_at,
        seconds=run.seconds,
        details={
            "arguments": _json_or_text(run.arguments),
            "output": _json_or_text(output),
            "ok": run.ok,
            "decision": run.decision,
            "rule": run.rule,
            "approval": run.approval,
        },
    )


def step_span(step: Step, prices: Mapping[str, ModelPrice], name: str) -> Span:
    span = model_span(
        name,
        step.agent,
        step.call,
        step.input_tokens,
        step.output_tokens,
        prices,
        {"text": step.text[:MAX_TEXT]} if step.text else {},
    )
    span.children = [tool_span(run, step.agent) for run in step.tool_runs]
    return span


def layer(name: str, agent: str, children: list[Span], details: dict[str, Any]) -> Span:
    """A span that holds others: their totals, from the first start to the last end."""
    span = Span(kind="layer", name=name, agent=agent, details=details, children=children)
    add_up(span)
    return span


def add_up(span: Span) -> None:
    """Totals and time envelope from the children (for layers and the run)."""
    measured = [c for c in span.children if c.started_at]
    if measured:
        span.started_at = min(c.started_at for c in measured)
        span.seconds = max(c.ended_at for c in measured) - span.started_at
    for c in span.children:
        span.input_tokens += c.input_tokens
        span.cached_tokens += c.cached_tokens
        span.output_tokens += c.output_tokens
        span.cost_micro_usd += c.cost_micro_usd


def by_start(spans: list[Span]) -> list[Span]:
    """In the order they started; unmeasured spans keep their place at the front."""
    return sorted(spans, key=lambda s: s.started_at)


def department_span(d: DepartmentResult, prices: Mapping[str, ModelPrice]) -> Span:
    children: list[Span] = []
    for turn in d.result.manager_turns:
        details: dict[str, Any] = {}
        if turn.decision is not None:
            details["decision"] = turn.decision.model_dump(mode="json")
        if turn.error:
            details["error"] = turn.error
        children.append(
            model_span(
                "manager",
                turn.agent,
                turn.call,
                turn.input_tokens,
                turn.output_tokens,
                prices,
                details,
            )
        )
    workers: dict[str, list[Step]] = {}
    for step in d.result.steps:
        workers.setdefault(step.agent, []).append(step)
    for agent, steps in workers.items():
        calls = [step_span(s, prices, f"model call {i}") for i, s in enumerate(steps, 1)]
        children.append(layer(agent.split(".")[-1], agent, calls, {}))
    name = d.name if d.round == 1 else f"{d.name} (round {d.round})"
    return layer(
        name,
        d.name,
        by_start(children),
        {
            "parts": d.parts,
            "stop_reason": d.result.stop_reason,
            "reply": d.result.answer[:MAX_TEXT],
            "round": d.round,
        },
    )


def build_trace(result: AgentResult, prices: Mapping[str, ModelPrice]) -> Span:
    """The run as a tree of spans. Works for any result: a paused run (triage only), an
    escalation (no departments) or a run that crossed several supervisor rounds."""
    children: list[Span] = []
    if result.triage is not None:
        details: dict[str, Any] = {}
        if result.triage.triage is not None:
            details["form"] = result.triage.triage.model_dump(mode="json")
        if result.plan is not None:
            details["plan"] = {
                "escalate": result.plan.escalate,
                "departments": result.plan.departments,
                "unhandled": result.plan.unhandled,
            }
        if result.triage.error:
            details["error"] = result.triage.error
        children.append(
            model_span(
                "triage",
                "main",
                result.triage.call,
                result.triage.input_tokens,
                result.triage.output_tokens,
                prices,
                details,
            )
        )
    children += [department_span(d, prices) for d in result.departments]
    # A one-agent run's own steps, and the merge's model calls, at the top level.
    children += [step_span(s, prices, s.agent or f"model call {s.number}") for s in result.steps]
    for review in result.reviews:
        details = {"round": review.round}
        if review.turn.verdict is not None:
            details["verdict"] = review.turn.verdict.model_dump(mode="json")
        if review.turn.error:
            details["error"] = review.turn.error
        children.append(
            model_span(
                "supervisor",
                "main",
                review.turn.call,
                review.turn.input_tokens,
                review.turn.output_tokens,
                prices,
                details,
            )
        )
    run = Span(
        kind="run",
        name="run",
        agent="main",
        details={
            "stop_reason": result.stop_reason,
            "resumed": result.resumed,
            "waiting_for": result.waiting_for,
        },
        children=by_start(children),
    )
    add_up(run)
    return run

"""Triage in front of the departments (Step 4.1), with parallel branches (Step 4.3).

    START → triage ─(Send)─▶ orders  ─┐
                     ├─(Send)─▶ billing ─┴─▶ merge ─▶ END
                     └──────▶ escalation ─────────▶ END

Triage lists each thing the customer asks for; plan() groups the parts by department.
The fan-out edge returns one Send per department involved, so one message can start
Orders, Billing or both. Branches started together run at the same time, and `merge`
runs once, after all of them have finished.

Each department is a subgraph with a manager and workers (departments.py, Step 4.2). It
gets the customer's whole message plus its own parts, and adds its result to
`department_results`. That key has a list reducer: two branches finishing in the same
step would otherwise both write one key, which LangGraph refuses.

`merge` passes a single department's reply straight through. With several departments,
or a part nobody handles, one model call rewrites the replies into one message.

Escalation hands over to a person (for now: the hand-over reply; Phase 6 adds the real
queue). Triage that fails or refuses also escalates, instead of crashing the conversation.
"""

import logging
import operator
import time
from datetime import date
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send

from support_agent.agents.departments import DEPARTMENTS, build_department
from support_agent.agents.graph_agent import _UnusedModel
from support_agent.agents.hand_loop import (
    HANDOVER_REPLY,
    AgentResult,
    DepartmentResult,
    Model,
    Step,
    StopReason,
)
from support_agent.agents.manager import ManagerModel, ManagerTurn
from support_agent.agents.tools import Tool
from support_agent.agents.triage import Plan, TriageModel, TriageTurn, plan

logger = logging.getLogger(__name__)

MERGE_INSTRUCTIONS = """\
You write the final reply to a customer of an Indian online store. Today is {today}.
Several teams each answered one part of the customer's message; their replies follow.
Combine them into one brief, friendly reply, in the order the customer asked.
- Keep every fact, amount, date and next step exactly as the teams wrote them. Add no
  new facts and drop nothing the customer needs.
- One greeting at most and one sign-off. Don't repeat yourself.
- If some parts have no team, say a colleague will follow up on them."""


def merge_messages(
    message: str, results: list[DepartmentResult], unhandled: list[str]
) -> list[dict[str, Any]]:
    """What the merge call reads: the customer's message, then each team's reply."""
    messages: list[dict[str, Any]] = [{"role": "user", "content": message}]
    for d in results:
        parts = "; ".join(d.parts)
        team = DEPARTMENTS[d.name].team
        content = f"Reply from the {team} team (it handled: {parts}):\n\n{d.result.answer}"
        messages.append({"role": "developer", "content": content})
    if unhandled:
        parts = "; ".join(unhandled)
        messages.append({"role": "developer", "content": f"No team handles: {parts}"})
    return messages


def joined(results: list[DepartmentResult]) -> str:
    """The fallback when the merge call fails: the replies one after another."""
    return "\n\n".join(d.result.answer for d in results)


class RoutedState(TypedDict):
    question: str
    triage: TriageTurn | None
    plan: Plan | None
    # Each department adds its one result; the reducer collects them in Send order.
    department_results: Annotated[list[DepartmentResult], operator.add]
    result: AgentResult | None  # the final answer, set by merge or escalation


def build_routed_graph(
    triage_model: TriageModel,
    manager_model: ManagerModel,
    model: Model,
    *,
    tools: dict[str, Tool],
    max_steps: int,
    max_delegations: int,
    today: date,
    min_confidence: float,
) -> CompiledStateGraph[Any]:
    """The compiled triage graph. Run it with run_routed()."""
    merge_instructions = MERGE_INSTRUCTIONS.format(today=today.isoformat())

    async def triage(state: RoutedState) -> dict[str, Any]:
        try:
            turn = await triage_model.classify(state["question"])
        except Exception as exc:  # outage, bad key, unparsable reply: a person takes over
            logger.exception("Triage failed")
            turn = TriageTurn(None, error=type(exc).__name__)
        return {"triage": turn, "plan": plan(turn.triage, min_confidence)}

    def fan_out(state: RoutedState) -> str | list[Send]:
        """The conditional edge: escalation, or one Send per department involved. A Send's
        payload is that branch's input, so each department gets only its own parts."""
        message_plan = state["plan"]
        assert message_plan is not None  # the triage node always sets it
        if message_plan.escalate:
            return "escalation"
        started = time.perf_counter()
        return [
            Send(name, {"message": state["question"], "parts": parts, "started": started})
            for name, parts in message_plan.departments.items()
        ]

    async def merge(state: RoutedState) -> dict[str, Any]:
        """Runs once, after every branch has finished."""
        results = state["department_results"]
        message_plan = state["plan"]
        assert message_plan is not None
        # Any department that couldn't answer decides the stop reason: a person is needed.
        stop_reason: StopReason = next(
            (d.result.stop_reason for d in results if d.result.stop_reason != "answered"),
            "answered",
        )
        if len(results) == 1 and not message_plan.unhandled:
            # One department, nothing else asked: its reply is the answer, no extra call.
            answer = results[0].result.answer
            return {"result": AgentResult(answer, stop_reason, departments=results)}
        try:
            turn = await model.respond(
                instructions=merge_instructions,
                history=merge_messages(state["question"], results, message_plan.unhandled),
                tools=[],
            )
            step = Step(1, turn.text, [], turn.input_tokens, turn.output_tokens, agent="merge")
            answer, steps = turn.text.strip() or joined(results), [step]
        except Exception:
            logger.exception("Merging the replies failed")
            answer, steps = joined(results), []
        return {"result": AgentResult(answer, stop_reason, steps, departments=results)}

    async def escalation(state: RoutedState) -> dict[str, Any]:
        return {"result": AgentResult(HANDOVER_REPLY, "escalated")}

    builder = StateGraph(RoutedState)
    builder.add_node("triage", triage)
    for name in DEPARTMENTS:
        department = build_department(
            name,
            manager_model,
            model,
            tools=tools,
            max_steps=max_steps,
            max_delegations=max_delegations,
            today=today,
        )
        builder.add_node(name, department)  # a compiled graph as a node: a subgraph
        builder.add_edge(name, "merge")  # fan-in: merge waits for every branch sent
    builder.add_node("merge", merge)
    builder.add_node("escalation", escalation)
    builder.add_edge(START, "triage")
    builder.add_conditional_edges("triage", fan_out, [*DEPARTMENTS, "escalation"])
    builder.add_edge("merge", END)
    builder.add_edge("escalation", END)
    return builder.compile()


async def run_routed(
    question: str,
    *,
    triage_model: TriageModel,
    manager_model: ManagerModel,
    model: Model,
    tools: dict[str, Tool],
    max_steps: int,
    max_delegations: int,
    min_confidence: float,
    today: date | None = None,
) -> AgentResult:
    """Triage one customer message and answer it in the right departments. The result
    also carries the triage form, the plan and how long it all took."""
    graph = build_routed_graph(
        triage_model,
        manager_model,
        model,
        tools=tools,
        max_steps=max_steps,
        max_delegations=max_delegations,
        today=today or date.today(),
        min_confidence=min_confidence,
    )
    initial: RoutedState = {
        "question": question,
        "triage": None,
        "plan": None,
        "department_results": [],
        "result": None,
    }
    started = time.perf_counter()
    final = await graph.ainvoke(initial)
    result: AgentResult = final["result"]
    result.triage, result.plan = final["triage"], final["plan"]
    result.seconds = time.perf_counter() - started
    return result


class _UnusedTriage:
    """Stands in for triage when the graph is only drawn, never run."""

    async def classify(self, message: str) -> TriageTurn:
        raise RuntimeError("this graph is only for drawing")


class _UnusedManager:
    """Stands in for the managers when the graph is only drawn, never run."""

    async def decide(self, **_: Any) -> ManagerTurn:
        raise RuntimeError("this graph is only for drawing")


def draw_routed_graph() -> str:
    """The triage graph as a Mermaid diagram, with the departments drawn open (xray)."""
    graph = build_routed_graph(
        _UnusedTriage(),
        _UnusedManager(),
        _UnusedModel(),
        tools={},
        max_steps=1,
        max_delegations=1,
        today=date.today(),
        min_confidence=0.5,
    )
    return graph.get_graph(xray=1).draw_mermaid()

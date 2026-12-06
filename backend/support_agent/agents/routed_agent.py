"""Triage in front of the departments (Step 4.1): a model sorts the message, then a
conditional edge sends it to one department.

    START → triage ─(route)─▶ orders     ─▶ END
                      ├──────▶ billing    ─▶ END
                      └──────▶ escalation ─▶ END

Each department is a subgraph with a manager and workers (departments.py, Step 4.2),
added as a node. It shares `question` and `result` with this graph, which is how the
question goes in and the answer comes out.

Escalation hands over to a person (for now: the hand-over reply; Phase 6 adds the real
queue). Triage that fails or refuses also escalates, instead of crashing the conversation.
"""

import dataclasses
import logging
from datetime import date
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from support_agent.agents.departments import build_department
from support_agent.agents.graph_agent import _UnusedModel
from support_agent.agents.hand_loop import HANDOVER_REPLY, AgentResult, Model
from support_agent.agents.manager import ManagerModel, ManagerTurn
from support_agent.agents.tools import Tool
from support_agent.agents.triage import Route, TriageModel, TriageTurn, route

logger = logging.getLogger(__name__)


class RoutedState(TypedDict):
    question: str
    triage: TriageTurn | None
    route: Route | None
    result: AgentResult | None  # the department's (or escalation's) result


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

    async def triage(state: RoutedState) -> dict[str, Any]:
        try:
            turn = await triage_model.classify(state["question"])
        except Exception as exc:  # outage, bad key, unparsable reply: a person takes over
            logger.exception("Triage failed")
            turn = TriageTurn(None, error=type(exc).__name__)
        return {"triage": turn, "route": route(turn.triage, min_confidence)}

    async def escalation(state: RoutedState) -> dict[str, Any]:
        return {"result": AgentResult(HANDOVER_REPLY, "escalated")}

    def next_node(state: RoutedState) -> str:
        """The conditional edge: the triage node already decided, this just reads it."""
        assert state["route"] is not None  # the triage node always sets it
        return state["route"]

    builder = StateGraph(RoutedState)
    builder.add_node("triage", triage)
    for name in ("orders", "billing"):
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
    builder.add_node("escalation", escalation)
    builder.add_edge(START, "triage")
    builder.add_conditional_edges("triage", next_node, ["orders", "billing", "escalation"])
    for name in ("orders", "billing", "escalation"):
        builder.add_edge(name, END)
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
    """Triage one customer message and answer it in the right department. The result
    also carries the triage form and the route taken."""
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
    initial: RoutedState = {"question": question, "triage": None, "route": None, "result": None}
    final = await graph.ainvoke(initial)
    result: AgentResult = final["result"]
    return dataclasses.replace(result, triage=final["triage"], route=final["route"])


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

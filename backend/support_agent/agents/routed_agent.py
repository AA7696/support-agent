"""Triage in front of the agent (Step 4.1): a cheap model sorts the message, then a
conditional edge sends it to one department.

    START → triage ─(route)─▶ orders     ─▶ END
                      ├──────▶ billing    ─▶ END
                      └──────▶ escalation ─▶ END

Each department is the Step 3.3 agent with its own instructions and only its own tools,
run from inside its node. Step 4.2 turns the departments into real subgraphs, with a
manager and workers.

Escalation hands over to a person (for now: the hand-over reply; Phase 6 adds the real
queue). Triage that fails or refuses also escalates, instead of crashing the conversation.
"""

import dataclasses
import logging
from dataclasses import dataclass
from datetime import date
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from support_agent.agents.graph_agent import _UnusedModel, run_agent_graph
from support_agent.agents.hand_loop import HANDOVER_REPLY, INSTRUCTIONS, AgentResult, Model
from support_agent.agents.tools import Tool
from support_agent.agents.triage import Department, Route, TriageModel, TriageTurn, route

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DepartmentSetup:
    instructions: str  # a template with a {today} slot
    tool_names: tuple[str, ...]


DEPARTMENTS: dict[Department, DepartmentSetup] = {
    "orders": DepartmentSetup(
        INSTRUCTIONS
        + """
- You are on the Orders team: order status, delivery, tracking, cancellations, wrong or
  missing items. For refunds and payments, say the Billing team will follow up.""",
        ("lookup_order", "track_shipment", "search_policy"),
    ),
    "billing": DepartmentSetup(
        INSTRUCTIONS
        + """
- You are on the Billing team: refunds, returns, payments and charges. For where a parcel
  is, say the Orders team will follow up.""",
        ("lookup_order", "get_payments", "search_policy"),
    ),
}


class RoutedState(TypedDict):
    question: str
    triage: TriageTurn | None
    route: Route | None
    result: AgentResult | None  # the department's (or escalation's) result


def build_routed_graph(
    triage_model: TriageModel,
    model: Model,
    *,
    tools: dict[str, Tool],
    max_steps: int,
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

    def department(name: Department) -> Any:
        setup = DEPARTMENTS[name]

        async def node(state: RoutedState) -> dict[str, Any]:
            # Only this department's tools: the model is never even offered the others.
            own_tools = {tool_name: tools[tool_name] for tool_name in setup.tool_names}
            result = await run_agent_graph(
                state["question"],
                model=model,
                tools=own_tools,
                max_steps=max_steps,
                today=today,
                instructions=setup.instructions,
            )
            return {"result": result}

        return node

    async def escalation(state: RoutedState) -> dict[str, Any]:
        return {"result": AgentResult(HANDOVER_REPLY, "escalated")}

    def next_node(state: RoutedState) -> str:
        """The conditional edge: the triage node already decided, this just reads it."""
        assert state["route"] is not None  # the triage node always sets it
        return state["route"]

    builder = StateGraph(RoutedState)
    builder.add_node("triage", triage)
    builder.add_node("orders", department("orders"))
    builder.add_node("billing", department("billing"))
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
    model: Model,
    tools: dict[str, Tool],
    max_steps: int,
    min_confidence: float,
    today: date | None = None,
) -> AgentResult:
    """Triage one customer message and answer it in the right department. The result
    also carries the triage form and the route taken."""
    graph = build_routed_graph(
        triage_model,
        model,
        tools=tools,
        max_steps=max_steps,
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


def draw_routed_graph() -> str:
    """The triage graph as a Mermaid diagram."""
    graph = build_routed_graph(
        _UnusedTriage(),
        _UnusedModel(),
        tools={},
        max_steps=1,
        today=date.today(),
        min_confidence=0.5,
    )
    return graph.get_graph().draw_mermaid()

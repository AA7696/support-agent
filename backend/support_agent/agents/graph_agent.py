"""The Step 3.1 agent rebuilt as a LangGraph graph (Step 3.2). Same behaviour, new shape.

    START → agent ─(tools wanted)─▶ tools ─(steps left)─▶ agent
              └─(answer / empty)─▶ END      └─(step limit)─▶ END

What moved where, compared with hand_loop.run_agent():

- local variables (history, steps, the loop counter)  → AgentState, with reducers
- "ask the model" / "run the tools" blocks             → the agent and tools nodes
- `if not turn.tool_requests: return ...`              → the agent node sets stop_reason,
                                                          and a conditional edge reads it
- the `for` loop                                        → the edge tools → agent

The model, the tools and run_tool() are reused unchanged, so only the control flow is
LangGraph's. The model and tools reach the nodes through a closure, not the state: the
state holds only data, because Phase 5.2 saves it to Postgres after every node.
"""

import operator
from datetime import date
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from support_agent.agents.hand_loop import (
    HANDOVER_REPLY,
    HOLDING_REPLY,
    INSTRUCTIONS,
    SINGLE_AGENT,
    AgentResult,
    Model,
    ModelTurn,
    Step,
    StopReason,
    run_tool,
)
from support_agent.agents.tools import Tool
from support_agent.approvals import ApprovalDecision, ApprovalRequest
from support_agent.policy import Policy, PolicyResult, ToolCallRecord


class AgentState(TypedDict):
    """Everything the graph knows. A node returns only the keys it changes; LangGraph
    merges them in: keys with a reducer are combined with the old value (operator.add
    appends lists), the others are replaced."""

    messages: Annotated[list[Any], operator.add]  # the history sent to the model
    steps: Annotated[list[Step], operator.add]  # the trace, one entry per model call
    model_calls: int
    last_turn: ModelTurn | None  # the model's latest reply, for the tools node
    answer: str
    stop_reason: StopReason | None  # set by the node that ends the run


def build_graph(
    model: Model,
    *,
    tools: dict[str, Tool],
    policy: Policy,
    max_steps: int,
    today: date,
    instructions: str = INSTRUCTIONS,
    agent: str = SINGLE_AGENT,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
) -> CompiledStateGraph[Any]:
    """The compiled agent graph. Run it with run_agent_graph(), or ainvoke() it directly.
    `instructions` is a template with a {today} slot; each department has its own (4.1).
    Every tool call is checked by `policy` as `agent` (6.1). A checkpointer lets an action
    that needs a person pause the run (8.3: the single agent in the evaluation)."""
    tool_schemas = [t.schema for t in tools.values()]
    instructions = instructions.format(today=today.isoformat())

    async def agent_node(state: AgentState) -> dict[str, Any]:
        """Ask the model. With no tool requests, its reply is the answer and the run ends."""
        turn = await model.respond(
            instructions=instructions, history=state["messages"], tools=tool_schemas
        )
        update: dict[str, Any] = {
            "messages": turn.history_items,
            "model_calls": state["model_calls"] + 1,
            "last_turn": turn,
        }
        if not turn.tool_requests:
            step = Step(
                update["model_calls"],
                turn.text,
                [],
                turn.input_tokens,
                turn.output_tokens,
                call=turn.call,
            )
            empty = not turn.text.strip()
            update |= {
                "steps": [step],
                "answer": HANDOVER_REPLY if empty else turn.text,
                "stop_reason": "empty_reply" if empty else "answered",
            }
        return update

    async def tools_node(state: AgentState) -> dict[str, Any]:
        """Run every tool the model asked for and add the results to the history. Out of
        steps afterwards: end with the hand-over reply, as the hand-written loop does."""
        turn = state["last_turn"]
        assert turn is not None  # the agent node always runs first
        runs = [
            await run_tool(tools, request, agent=agent, policy=policy)
            for request in turn.tool_requests
        ]
        outputs = [
            {"type": "function_call_output", "call_id": request.call_id, "output": run.output}
            for request, run in zip(turn.tool_requests, runs, strict=True)
        ]
        step = Step(
            state["model_calls"],
            turn.text,
            runs,
            turn.input_tokens,
            turn.output_tokens,
            call=turn.call,
        )
        update: dict[str, Any] = {"messages": outputs, "steps": [step]}
        if state["model_calls"] >= max_steps:
            update |= {"answer": HANDOVER_REPLY, "stop_reason": "step_limit"}
        return update

    def stop_or(next_node: str) -> Any:
        """A conditional edge: END once a node has set a stop reason, else next_node."""

        def route(state: AgentState) -> str:
            return END if state["stop_reason"] else next_node

        return route

    builder = StateGraph(AgentState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_edge(START, "agent")
    # The list names every possible target, so the diagram can draw the edges.
    builder.add_conditional_edges("agent", stop_or("tools"), ["tools", END])
    builder.add_conditional_edges("tools", stop_or("agent"), ["agent", END])
    return builder.compile(checkpointer=checkpointer)


async def run_agent_graph(
    question: str,
    *,
    model: Model,
    tools: dict[str, Tool],
    policy: Policy,
    max_steps: int,
    today: date | None = None,
    instructions: str = INSTRUCTIONS,
    agent: str = SINGLE_AGENT,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    thread_id: str | None = None,
) -> AgentResult:
    """Answer one customer message through the graph. Same signature and result as
    hand_loop.run_agent(), so callers can't tell the two engines apart.

    With a checkpointer and a thread id (Step 8.3), an action the policy holds for a
    person pauses the run: the result is "waiting_approval" with the holding reply, as
    for run_routed(). Without them, the model is told a colleague will review it."""
    if (checkpointer is None) != (thread_id is None):
        raise ValueError("give both a checkpointer and a thread id, or neither")
    graph = build_graph(
        model,
        tools=tools,
        policy=policy,
        max_steps=max_steps,
        today=today or date.today(),
        instructions=instructions,
        agent=agent,
        checkpointer=checkpointer,
    )
    config: RunnableConfig = {"recursion_limit": 2 * max_steps + 2}
    if thread_id is not None:
        config["configurable"] = {"thread_id": thread_id}
    initial: AgentState = {
        "messages": [{"role": "user", "content": question}],
        "steps": [],
        "model_calls": 0,
        "last_turn": None,
        "answer": "",
        "stop_reason": None,
    }
    # Our step limit ends the run after max_steps agent + tools pairs. LangGraph's own
    # recursion limit (about 10,000 steps by default) is only a backstop if that logic
    # ever breaks; hitting it raises GraphRecursionError.
    final = await graph.ainvoke(initial, config)
    if checkpointer is not None:
        paused = (await graph.aget_state(config)).interrupts
        if paused:
            waiting = [str(i.value["approval_id"]) for i in paused]
            return AgentResult(
                HOLDING_REPLY, "waiting_approval", final["steps"], waiting_for=waiting
            )
    return AgentResult(final["answer"], final["stop_reason"], final["steps"])


class _UnusedModel:
    """Stands in for the model when the graph is only drawn, never run."""

    async def respond(self, **_: Any) -> ModelTurn:
        raise RuntimeError("this graph is only for drawing")


class DrawingPolicy:
    """Stands in for the policy when a graph is only drawn: it allows nothing."""

    async def decide(self, agent: str, tool: str, args: Any) -> PolicyResult:
        raise RuntimeError("this graph is only for drawing")

    async def ask_person(self, request: ApprovalRequest) -> ApprovalDecision | None:
        raise RuntimeError("this graph is only for drawing")

    async def record(self, call: ToolCallRecord) -> None:
        raise RuntimeError("this graph is only for drawing")


def draw_graph() -> str:
    """The graph as a Mermaid diagram (paste it into https://mermaid.live)."""
    graph = build_graph(
        _UnusedModel(), tools={}, policy=DrawingPolicy(), max_steps=1, today=date.today()
    )
    return graph.get_graph().draw_mermaid()

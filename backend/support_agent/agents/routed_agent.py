"""Triage in front of the departments (Step 4.1), with parallel branches (Step 4.3) and
a supervisor checking every reply (Step 4.4).

    START → triage ─(Send)─▶ orders  ─┐
                     ├─(Send)─▶ billing ─┴─▶ merge ─▶ supervisor ─(approve, hand over)─▶ END
                     └──────▶ escalation ─▶ END            │
               retry: Send to the departments at fault ◀───┤
                      or back to merge only ◀──────────────┘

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

The supervisor (supervisor.py) checks each draft against the tool results. On a retry,
only the departments its problems name run again, with the critique; a problem no single
department owns re-runs just the merge. A retry adds a round: `department_results` keeps
every attempt (the trace shows them all) and merge reads each department's latest one.
After `max_retries` retries, a draft still rejected goes to a person, as does a failed
supervisor call: an unchecked reply never goes out. The fixed hand-over reply skips the
supervisor, since no model wrote it.
"""

import logging
import operator
import time
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, Interrupt, Send

from support_agent.agents.departments import DEPARTMENTS, build_department
from support_agent.agents.graph_agent import DrawingPolicy, _UnusedModel
from support_agent.agents.hand_loop import (
    HANDOVER_REPLY,
    HOLDING_REPLY,
    AgentResult,
    DepartmentResult,
    Model,
    Step,
    StopReason,
)
from support_agent.agents.internal_names import plain
from support_agent.agents.manager import ManagerModel, ManagerTurn
from support_agent.agents.supervisor import (
    SUPERVISOR_INSTRUCTIONS,
    Review,
    SupervisorModel,
    SupervisorTurn,
    critique,
    review_messages,
)
from support_agent.agents.tools import Tool
from support_agent.agents.triage import (
    Department,
    Plan,
    TriageModel,
    TriageTurn,
    flag_reason,
    plan,
)
from support_agent.events import FlagCallback, StepCallback, agent_label
from support_agent.policy import Policy

logger = logging.getLogger(__name__)

MERGE_INSTRUCTIONS = """\
You write the final reply to a customer of an Indian online store. Today is {today}.
Several teams each answered one part of the customer's message; their replies follow.
Combine them into one brief, friendly reply, in the order the customer asked.
- Keep every fact, amount, date and next step exactly as the teams wrote them. Add no
  new facts and drop nothing the customer needs.
- One greeting at most and one sign-off. Don't repeat yourself.
- If some parts have no team, say a colleague will follow up on them.
- Never name the teams' workers or tools (such as refund_desk or issue_refund): say "I"
  or "our refunds team"."""


def merge_messages(
    message: str, results: list[DepartmentResult], unhandled: list[str], feedback: str = ""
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
    if feedback:  # a retry: the supervisor's critique of the last combined reply
        messages.append({"role": "developer", "content": feedback})
    return messages


def joined(results: list[DepartmentResult]) -> str:
    """The fallback when the merge call fails: the replies one after another."""
    return "\n\n".join(d.result.answer for d in results)


def latest(results: list[DepartmentResult]) -> list[DepartmentResult]:
    """Each department's latest attempt, in the order the departments first ran."""
    by_name: dict[Department, DepartmentResult] = {}
    for d in results:
        by_name[d.name] = d  # a later round replaces the earlier one, keeping its place
    return list(by_name.values())


TEAMS: dict[Department, str] = {name: setup.team for name, setup in DEPARTMENTS.items()}


class RoutedState(TypedDict):
    question: str
    triage: TriageTurn | None
    plan: Plan | None
    # Each department adds its one result per round; the reducer collects them in Send
    # order. Retries add more, so this holds every attempt (latest() picks the current).
    department_results: Annotated[list[DepartmentResult], operator.add]
    merge_steps: Annotated[list[Step], operator.add]  # a merge step's number is its round
    draft: AgentResult | None  # the reply merge wrote this round, for the supervisor
    reviews: Annotated[list[Review], operator.add]  # one per round the supervisor checked
    result: AgentResult | None  # the final answer, set by the supervisor or escalation


def build_routed_graph(
    triage_model: TriageModel,
    manager_model: ManagerModel,
    model: Model,
    supervisor_model: SupervisorModel,
    *,
    tools: dict[str, Tool],
    policy: Policy,
    max_steps: int,
    max_delegations: int,
    max_retries: int,
    today: date,
    min_confidence: float,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    on_flag: FlagCallback | None = None,
) -> CompiledStateGraph[Any]:
    """The compiled triage graph. Run it with run_routed(). With a checkpointer, its state
    is saved after every step, departments and worker agents included (Step 5.2)."""
    merge_instructions = MERGE_INSTRUCTIONS.format(today=today.isoformat())
    supervisor_instructions = SUPERVISOR_INSTRUCTIONS.format(today=today.isoformat())

    async def triage(state: RoutedState) -> dict[str, Any]:
        try:
            turn = await triage_model.classify(state["question"])
        except Exception as exc:  # outage, bad key, unparsable reply: a person takes over
            logger.exception("Triage failed")
            turn = TriageTurn(None, error=type(exc).__name__)
        # A suspicious message is flagged before any department starts (Step 6.3), so
        # every tool call of the run already sees the flag.
        reason = flag_reason(turn.triage, state["question"])
        if reason is not None and on_flag is not None:
            await on_flag(reason)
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
        """Runs once per round, after every branch sent in it has finished. Writes the
        draft; the supervisor decides whether it goes out."""
        results = latest(state["department_results"])
        message_plan = state["plan"]
        assert message_plan is not None
        reviews = state["reviews"]
        this_round = len(reviews) + 1
        # Any department that couldn't answer decides the stop reason: a person is needed.
        stop_reason: StopReason = next(
            (d.result.stop_reason for d in results if d.result.stop_reason != "answered"),
            "answered",
        )
        if stop_reason == "answered" and message_plan.unhandled:
            # The reply promises a colleague for the parts no team handles (Step 8.2): the
            # run hands the conversation over, so a person really sees it.
            stop_reason = "partly_answered"
        if len(results) == 1 and not message_plan.unhandled:
            # One department, nothing else asked: its reply is the answer, no extra call.
            answer = results[0].result.answer
            return {"draft": AgentResult(answer, stop_reason, departments=results)}
        feedback = ""
        if reviews and (verdict := reviews[-1].turn.verdict) is not None:
            feedback = critique(verdict, reviews[-1].draft, None)
        try:
            turn = await model.respond(
                instructions=merge_instructions,
                history=merge_messages(
                    state["question"], results, message_plan.unhandled, feedback
                ),
                tools=[],
            )
            step = Step(
                this_round,
                turn.text,
                [],
                turn.input_tokens,
                turn.output_tokens,
                agent="merge",
                call=turn.call,
            )
            answer, steps = turn.text.strip() or joined(results), [step]
        except Exception:
            logger.exception("Merging the replies failed")
            answer, steps = joined(results), []
        draft = AgentResult(answer, stop_reason, steps, departments=results)
        return {"draft": draft, "merge_steps": steps}

    async def supervisor(state: RoutedState) -> dict[str, Any]:
        """Checks the draft. Sets the final result, unless it sends the draft back."""
        draft, message_plan = state["draft"], state["plan"]
        assert draft is not None and message_plan is not None

        def final(answer: str, stop_reason: StopReason, reviews: list[Review]) -> AgentResult:
            return AgentResult(
                answer,
                stop_reason,
                state["merge_steps"],
                departments=state["department_results"],
                reviews=reviews,
            )

        if draft.answer == HANDOVER_REPLY:  # our fixed text: nothing a model wrote to check
            return {"result": final(draft.answer, draft.stop_reason, state["reviews"])}
        this_round = len(state["reviews"]) + 1
        try:
            turn = await supervisor_model.review(
                instructions=supervisor_instructions,
                messages=review_messages(
                    state["question"],
                    draft.departments,
                    TEAMS,
                    message_plan.unhandled,
                    draft.answer,
                ),
            )
        except Exception as exc:  # outage, or a form that fails its validator
            logger.exception("The supervisor failed")
            turn = SupervisorTurn(None, error=type(exc).__name__)
        review = Review(this_round, draft.answer, turn)
        reviews = [*state["reviews"], review]
        verdict = turn.verdict
        if verdict is None:  # fail closed: an unchecked draft is never sent
            return {
                "reviews": [review],
                "result": final(HANDOVER_REPLY, "supervisor_failed", reviews),
            }
        if verdict.action == "approve":
            return {"reviews": [review], "result": final(draft.answer, draft.stop_reason, reviews)}
        if verdict.action == "escalate":
            result = final(HANDOVER_REPLY, "supervisor_escalated", reviews)
            return {"reviews": [review], "result": result}
        if this_round > max_retries:  # the graph counts retries, not the model
            return {"reviews": [review], "result": final(HANDOVER_REPLY, "review_limit", reviews)}
        return {"reviews": [review]}  # a retry: after_review() picks who goes again

    def after_review(state: RoutedState) -> str | list[Send]:
        """The conditional edge after the supervisor: END once there's a result, else a
        retry. The departments its problems name run again, each with its own critique;
        if it names none of this message's departments, only the merge runs again (with
        one department there is no merge call, so that department runs again)."""
        if state["result"] is not None:
            return END
        message_plan, review = state["plan"], state["reviews"][-1]
        verdict = review.turn.verdict
        assert message_plan is not None and verdict is not None
        named = {p.department for p in verdict.problems}
        targets = [name for name in message_plan.departments if name in named]
        if not targets:
            if len(message_plan.departments) > 1:
                return "merge"
            targets = list(message_plan.departments)
        previous = {d.name: d.result.answer for d in latest(state["department_results"])}
        started = time.perf_counter()
        return [
            Send(
                name,
                {
                    "message": state["question"],
                    "parts": message_plan.departments[name],
                    "started": started,
                    "round": review.round + 1,
                    "feedback": critique(verdict, previous[name], name),
                },
            )
            for name in targets
        ]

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
            policy=policy,
            max_steps=max_steps,
            max_delegations=max_delegations,
            today=today,
        )
        builder.add_node(name, department)  # a compiled graph as a node: a subgraph
        builder.add_edge(name, "merge")  # fan-in: merge waits for every branch sent
    builder.add_node("merge", merge)
    builder.add_node("supervisor", supervisor)
    builder.add_node("escalation", escalation)
    builder.add_edge(START, "triage")
    builder.add_conditional_edges("triage", fan_out, [*DEPARTMENTS, "escalation"])
    builder.add_edge("merge", "supervisor")
    builder.add_conditional_edges("supervisor", after_review, [*DEPARTMENTS, "merge", END])
    builder.add_edge("escalation", END)
    return builder.compile(checkpointer=checkpointer)


async def run_routed(
    question: str,
    *,
    triage_model: TriageModel,
    manager_model: ManagerModel,
    model: Model,
    supervisor_model: SupervisorModel,
    tools: dict[str, Tool],
    policy: Policy,
    max_steps: int,
    max_delegations: int,
    max_retries: int,
    min_confidence: float,
    today: date | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    thread_id: str | None = None,
    on_step: StepCallback | None = None,
    decisions: Mapping[str, dict[str, Any]] | None = None,
    on_flag: FlagCallback | None = None,
) -> AgentResult:
    """Triage one customer message, answer it in the right departments and have the
    supervisor check the reply. The result also carries the triage form, the plan, every
    review and how long it all took.

    With a checkpointer and a thread id (Step 5.2), each step is saved before the next one
    starts (durability "sync"), and a thread that already has state is not started again:
    - unfinished (a worker died, or an attempt failed): it continues from the last
      checkpoint; only the step that was cut off runs again;
    - finished (the run ended, but its result was never stored): its result is returned
      as it is, without running anything.
    Either way `result.resumed` is True.

    `on_step(agent, node)` (Step 5.3) is awaited each time a node finishes, at every level:
    `("main", "triage")`, `("billing", "manager")`, `("billing/payments", "tools")`...
    The worker publishes these as live updates.

    Pauses (Step 6.2): when an action waits for a person, the run stops and the result's
    stop reason is "waiting_approval", with the holding reply and the ids of the
    approvals it waits for. To carry on, call again on the same thread with `decisions`:
    approval id -> the decision as JSON. Each paused action gets its own decision through
    Command(resume={interrupt id: decision}); one still undecided pauses again.

    `on_flag(reason)` (Step 6.3) is awaited when the message looks like an attempt to
    manipulate the system (triage.flag_reason), before any department starts."""
    if (checkpointer is None) != (thread_id is None):
        raise ValueError("give both a checkpointer and a thread id, or neither")
    graph = build_routed_graph(
        triage_model,
        manager_model,
        model,
        supervisor_model,
        tools=tools,
        policy=policy,
        max_steps=max_steps,
        max_delegations=max_delegations,
        max_retries=max_retries,
        today=today or date.today(),
        min_confidence=min_confidence,
        checkpointer=checkpointer,
        on_flag=on_flag,
    )
    config: RunnableConfig = {"configurable": {"thread_id": thread_id}} if thread_id else {}
    initial: RoutedState | Command[Any] | None = {
        "question": question,
        "triage": None,
        "plan": None,
        "department_results": [],
        "merge_steps": [],
        "draft": None,
        "reviews": [],
        "result": None,
    }
    resumed = False
    if checkpointer is not None:
        saved = await graph.aget_state(config)
        if saved.next:  # unfinished: continue it
            initial, resumed = None, True
            if saved.interrupts:  # paused for people: each interrupt gets its decision
                initial = Command(resume=resume_values(saved.interrupts, decisions or {}))
        elif saved.values.get("result") is not None:  # finished: nothing left to run
            return finish(saved.values, resumed=True, seconds=0.0)
    started = time.perf_counter()
    final: dict[str, Any] | None = None
    # "updates": each node's output as it finishes, from subgraphs and the graphs run inside
    # nodes too (subgraphs=True); "values": the whole state after each top-level step, the
    # last of which is the final state.
    async for namespace, mode, chunk in graph.astream(
        initial,
        config,
        stream_mode=["updates", "values"],
        subgraphs=True,
        durability="sync" if checkpointer else None,
    ):
        if mode == "values" and not namespace:
            final = chunk  # type: ignore[assignment]  # mode "values": a state dict
        elif mode == "updates" and on_step is not None:
            for node in chunk:
                if not node.startswith("__"):  # skip LangGraph's own entries
                    await on_step(agent_label(namespace), node)
    assert final is not None
    seconds = time.perf_counter() - started
    if checkpointer is not None:
        paused = (await graph.aget_state(config)).interrupts
        if paused:
            waiting = [str(i.value["approval_id"]) for i in paused]
            result = AgentResult(HOLDING_REPLY, "waiting_approval", waiting_for=waiting)
            result.seconds, result.resumed = seconds, resumed
            # What's known so far, for the trace view (Step 7.2): the paused departments'
            # work is still inside their own state and joins the trace when the run ends.
            result.triage, result.plan = final.get("triage"), final.get("plan")
            return result
    return finish(final, resumed=resumed, seconds=seconds)


def resume_values(
    interrupts: Sequence[Interrupt], decisions: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    """Interrupt id -> the decision for its approval, for those that have one."""
    return {
        i.id: decisions[approval]
        for i in interrupts
        if (approval := str(i.value.get("approval_id"))) in decisions
    }


def finish(final: dict[str, Any], *, resumed: bool, seconds: float) -> AgentResult:
    """The result from the graph's final state, with the triage form and the plan."""
    result: AgentResult = final["result"]
    # The last step before a reply leaves the agents: no internal name reaches a customer.
    result.answer = plain(result.answer)
    result.triage, result.plan = final["triage"], final["plan"]
    result.seconds, result.resumed = seconds, resumed
    return result


class _UnusedTriage:
    """Stands in for triage when the graph is only drawn, never run."""

    async def classify(self, message: str) -> TriageTurn:
        raise RuntimeError("this graph is only for drawing")


class _UnusedManager:
    """Stands in for the managers when the graph is only drawn, never run."""

    async def decide(self, **_: Any) -> ManagerTurn:
        raise RuntimeError("this graph is only for drawing")


class _UnusedSupervisor:
    """Stands in for the supervisor when the graph is only drawn, never run."""

    async def review(self, **_: Any) -> SupervisorTurn:
        raise RuntimeError("this graph is only for drawing")


def draw_routed_graph() -> str:
    """The triage graph as a Mermaid diagram, with the departments drawn open (xray)."""
    graph = build_routed_graph(
        _UnusedTriage(),
        _UnusedManager(),
        _UnusedModel(),
        _UnusedSupervisor(),
        tools={},
        policy=DrawingPolicy(),
        max_steps=1,
        max_delegations=1,
        max_retries=1,
        today=date.today(),
        min_confidence=0.5,
    )
    return graph.get_graph(xray=1).draw_mermaid()

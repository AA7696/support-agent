"""`uv run support-agent-ask "Where is ORD-10002?"`: ask the agent, see each step.

Prints every model call: the tools it asked for, what they returned, and the tokens used,
then the final answer. Needs OPENAI_API_KEY and STORE_API_TOKEN in .env, and store-api
running (`uv run store-api` in store_api/) for real order data.

By default the message goes through triage first (Step 4.1) and is answered by the Orders
or Billing department, where a manager delegates to workers (Step 4.2), or handed to a
person. A supervisor checks each reply and can send it back (Step 4.4). `--engine graph`
runs the single LangGraph agent (Step 3.2), `--engine hand` the hand-written loop (3.1).
`--show-graph` prints the engine's graph as a Mermaid diagram and needs no key.

Every tool call is checked by the policy engine (Step 6.1). The CLI has no database, so
it uses the default rules (policy.DEFAULT_RULES), the same values demo-store starts with.
Allowed actions really happen in the local store: a refund here is a refund there.
"""

import argparse
import asyncio
import dataclasses
import io
import sys
from typing import TextIO

from openai import APIError, AsyncOpenAI

from support_agent.agents.graph_agent import draw_graph, run_agent_graph
from support_agent.agents.hand_loop import (
    SINGLE_AGENT,
    AgentResult,
    Model,
    OpenAIModel,
    Step,
    run_agent,
)
from support_agent.agents.manager import ManagerModel, ManagerTurn, OpenAIManagerModel
from support_agent.agents.routed_agent import draw_routed_graph, run_routed
from support_agent.agents.store_client import (
    DEFAULT_STORE_TOKEN_REF,
    SecretNotFound,
    StoreClient,
    resolve_secret,
)
from support_agent.agents.store_tools import make_tools
from support_agent.agents.supervisor import OpenAISupervisorModel, Review, SupervisorModel
from support_agent.agents.tools import Tool
from support_agent.agents.triage import OpenAITriageModel, TriageModel
from support_agent.config import settings
from support_agent.policy import DEFAULT_RULES, Policy, RunFlag, StorePolicy, allowed_tools


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="support-agent-ask", description=__doc__.split("\n")[0])
    parser.add_argument("question", nargs="?", help="what the customer asks, in quotes")
    parser.add_argument(
        "--engine",
        choices=["triage", "graph", "hand"],
        default="triage",
        help=(
            "triage then a department (Step 4.1), one LangGraph agent (3.2) or the "
            "hand-written loop (3.1); default: %(default)s"
        ),
    )
    parser.add_argument(
        "--show-graph", action="store_true", help="print the engine's graph and exit"
    )
    parser.add_argument("--model", default=settings.openai_model, help="default: %(default)s")
    parser.add_argument(
        "--triage-model", default=settings.triage_model, help="default: %(default)s"
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=settings.triage_min_confidence,
        help="below this, triage hands over to a person; default: %(default)s",
    )
    parser.add_argument(
        "--max-delegations",
        type=int,
        default=settings.manager_max_delegations,
        help="tasks a manager may hand out per message; default: %(default)s",
    )
    parser.add_argument(
        "--supervisor-model", default=settings.supervisor_model, help="default: %(default)s"
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=settings.supervisor_max_retries,
        help="times the supervisor may send a reply back; default: %(default)s",
    )
    parser.add_argument(
        "--max-steps", type=int, default=settings.agent_max_steps, help="default: %(default)s"
    )
    parser.add_argument(
        "--customer",
        metavar="EMAIL",
        help="ask as this customer: only their own orders can be read or changed (Step 6.3). "
        "Without it, ownership isn't checked",
    )
    args = parser.parse_args(argv)
    if args.question is None and not args.show_graph:
        parser.error("a question is required (or use --show-graph)")
    return args


def short(text: str, limit: int = 160) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def print_triage(result: AgentResult, out: TextIO) -> None:
    turn = result.triage
    if turn is None:
        return
    print(
        f"\n── triage ({turn.input_tokens} in / {turn.output_tokens} out tokens)",
        file=out,
    )
    routes = ", ".join(result.routes)
    if turn.triage is None:
        print(f"   failed ({turn.error}) → {routes}", file=out)
        return
    t = turn.triage
    print(f"   triage: {t.urgency} · {t.mood} · {t.confidence:.2f} → {routes}", file=out)
    for request in t.requests:
        print(f"   · {request.category}: {short(request.part)}", file=out)
    print(f"   reason: {short(t.reason)}", file=out)


def print_manager_turn(turn: ManagerTurn, out: TextIO) -> None:
    print(
        f"\n── {turn.agent} ({turn.input_tokens} in / {turn.output_tokens} out tokens)",
        file=out,
    )
    decision = turn.decision
    if decision is None:
        print(f"   failed ({turn.error}) → hand over", file=out)
    elif decision.action == "delegate":
        print(f'   → {decision.worker}: "{short(decision.task)}"', file=out)
    else:
        print("   replies to the customer", file=out)


def print_step(step: Step, out: TextIO) -> None:
    who = f" · {step.agent}" if step.agent else ""
    print(
        f"\n── step {step.number}{who} ({step.input_tokens} in / {step.output_tokens} out tokens)",
        file=out,
    )
    if step.text and step.tool_runs:
        print(f"   says: {short(step.text)}", file=out)
    for run in step.tool_runs:
        mark = "✓" if run.ok else "✗"
        # Only refusals are worth a label: "allow" is what every working call got.
        verdict = f"  [{run.decision}: {run.rule}]" if run.decision not in ("", "allow") else ""
        print(f"   {mark} {run.name}({run.arguments}){verdict}", file=out)
        print(f"     → {short(run.output)}", file=out)
    if step.agent == "merge":
        print("   merges the departments' replies into one", file=out)
    elif not step.tool_runs:
        ending = "reports to its manager" if step.agent else "replies"
        print(f"   {ending} (no tool calls, so the loop stops)", file=out)


def print_agents(result: AgentResult, out: TextIO) -> None:
    """Manager decisions and agent steps, in the order they happened."""
    turns = iter(result.manager_turns)
    turn = next(turns, None)
    for index, step in enumerate(result.steps):
        while turn is not None and turn.after_steps <= index:
            print_manager_turn(turn, out)
            turn = next(turns, None)
        print_step(step, out)
    while turn is not None:
        print_manager_turn(turn, out)
        turn = next(turns, None)


def print_review(review: Review, out: TextIO) -> None:
    turn = review.turn
    print(
        f"\n── supervisor ({turn.input_tokens} in / {turn.output_tokens} out tokens)",
        file=out,
    )
    verdict = turn.verdict
    if verdict is None:
        print(f"   failed ({turn.error}) → hand over", file=out)
        return
    print(f"   {verdict.action}", file=out)
    for p in verdict.problems:
        who = f" · {p.department}" if p.department else ""
        print(f'   ✗ {p.check}{who}: "{short(p.quote, 80)}": {short(p.why)}', file=out)
    if verdict.feedback:
        print(f"   feedback: {short(verdict.feedback)}", file=out)


def print_trace(result: AgentResult, out: TextIO) -> None:
    print_triage(result, out)
    # Round by round: the departments that ran (in parallel, in the order triage listed
    # them), then the merge, then the supervisor. A retry starts the next round.
    rounds = max([1, *(d.round for d in result.departments), *(r.round for r in result.reviews)])
    for number in range(1, rounds + 1):
        departments = [d for d in result.departments if d.round == number]
        if number > 1:
            again = ", ".join(d.name for d in departments) or "the merge only"
            print(f"\n══ round {number}: sent back · retrying {again}", file=out)
        for d in departments:
            print(
                f"\n══ {d.name} ({d.seconds:.1f}s) · handles: {short('; '.join(d.parts))}", file=out
            )
            print_agents(d.result, out)
        # The merge step of this round (a merge step's number is its round), or, in round
        # 1, a single agent's own steps and manager turns.
        steps = [s for s in result.steps if s.agent != "merge" or s.number == number]
        if number > 1:
            steps = [s for s in steps if s.agent == "merge"]
        turns = result.manager_turns if number == 1 else []
        print_agents(dataclasses.replace(result, steps=steps, manager_turns=turns), out)
        for review in result.reviews:
            if review.round == number:
                print_review(review, out)
    if len(result.departments) > 1 and rounds == 1:
        times = " · ".join(f"{d.name} {d.seconds:.1f}s" for d in result.departments)
        print(f"\n══ in parallel: {times} · total {result.seconds:.1f}s", file=out)
    took = f" · {result.seconds:.1f}s" if result.seconds else ""
    print(
        f"\n══ stop reason: {result.stop_reason} · "
        f"{result.model_calls} model call{'' if result.model_calls == 1 else 's'} · "
        f"{result.input_tokens} in / {result.output_tokens} out tokens{took}\n",
        file=out,
    )
    print(result.answer, file=out)


async def ask(
    args: argparse.Namespace,
    model: Model,
    tools: dict[str, Tool],
    out: TextIO,
    triage_model: TriageModel | None = None,
    manager_model: ManagerModel | None = None,
    supervisor_model: SupervisorModel | None = None,
    *,
    policy: Policy,
    flag: RunFlag | None = None,
) -> AgentResult:
    flag = flag or RunFlag()

    async def on_flag(reason: str) -> None:
        flag.reason = reason  # every later action of the run waits for a person

    if args.engine == "triage":
        if triage_model is None or manager_model is None or supervisor_model is None:
            raise ValueError("the triage engine needs triage, manager and supervisor models")
        result = await run_routed(
            args.question,
            triage_model=triage_model,
            manager_model=manager_model,
            model=model,
            supervisor_model=supervisor_model,
            tools=tools,
            policy=policy,
            max_steps=args.max_steps,
            max_delegations=args.max_delegations,
            max_retries=args.max_retries,
            min_confidence=args.min_confidence,
            on_flag=on_flag,
        )
    else:
        run = run_agent_graph if args.engine == "graph" else run_agent
        result = await run(
            args.question, model=model, tools=tools, policy=policy, max_steps=args.max_steps
        )
    if getattr(args, "customer", None) is None:
        print("(no --customer: whose order it is wasn't checked)", file=out)
    if flag.reason is not None:
        print(f"⚑ flagged for staff: {flag.reason}", file=out)
    print_trace(result, out)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.show_graph:
        print(draw_routed_graph() if args.engine == "triage" else draw_graph())
        return 0
    if settings.openai_api_key is None:
        print("error: OPENAI_API_KEY is not set (add it to the repo's .env)", file=sys.stderr)
        return 1
    # The version 1 tenant's store. Once conversations arrive through the API, the URL and
    # the token reference come from the tenant's row instead.
    try:
        store_token = resolve_secret(DEFAULT_STORE_TOKEN_REF)
    except SecretNotFound as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    # Windows falls back to the old cp1252 encoding when output is piped or redirected,
    # which can't print "─", "✓" or "₹". Always write UTF-8.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    client = AsyncOpenAI(api_key=settings.openai_api_key.get_secret_value(), timeout=60)
    model = OpenAIModel(client, args.model)
    triage_model = OpenAITriageModel(client, args.triage_model)
    manager_model = OpenAIManagerModel(client, args.model)
    supervisor_model = OpenAISupervisorModel(client, args.supervisor_model)

    async def run() -> None:
        async with StoreClient(settings.store_api_url, store_token) as store:
            tools = make_tools(store)
            if args.engine != "triage":  # one agent: offered only what it may use
                tools = allowed_tools(DEFAULT_RULES, SINGLE_AGENT, tools)
            flag = RunFlag()
            policy = StorePolicy(DEFAULT_RULES, store, customer=args.customer, flag=flag)
            await ask(
                args,
                model,
                tools,
                sys.stdout,
                triage_model,
                manager_model,
                supervisor_model,
                policy=policy,
                flag=flag,
            )

    try:
        asyncio.run(run())
    except APIError as exc:  # bad key, unknown model, rate limit, network...
        print(f"error: OpenAI refused the request: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

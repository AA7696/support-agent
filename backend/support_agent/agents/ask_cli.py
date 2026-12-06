"""`uv run support-agent-ask "Where is ORD-10002?"`: ask the agent, see each step.

Prints every model call: the tools it asked for, what they returned, and the tokens used,
then the final answer. Needs OPENAI_API_KEY and STORE_API_TOKEN in .env, and store-api
running (`uv run store-api` in store_api/) for real order data.

`--engine graph` runs the LangGraph version (Step 3.2) instead of the hand-written loop;
`--show-graph` prints that graph as a Mermaid diagram and needs no key.
"""

import argparse
import asyncio
import io
import sys
from typing import TextIO

from openai import APIError, AsyncOpenAI

from support_agent.agents.graph_agent import draw_graph, run_agent_graph
from support_agent.agents.hand_loop import AgentResult, Model, OpenAIModel, run_agent
from support_agent.agents.store_client import (
    DEFAULT_STORE_TOKEN_REF,
    SecretNotFound,
    StoreClient,
    resolve_secret,
)
from support_agent.agents.store_tools import make_tools
from support_agent.agents.tools import Tool
from support_agent.config import settings


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="support-agent-ask", description=__doc__.split("\n")[0])
    parser.add_argument("question", nargs="?", help="what the customer asks, in quotes")
    parser.add_argument(
        "--engine",
        choices=["hand", "graph"],
        default="hand",
        help="hand-written loop (Step 3.1) or LangGraph (Step 3.2); default: %(default)s",
    )
    parser.add_argument(
        "--show-graph", action="store_true", help="print the LangGraph diagram and exit"
    )
    parser.add_argument("--model", default=settings.openai_model, help="default: %(default)s")
    parser.add_argument(
        "--max-steps", type=int, default=settings.agent_max_steps, help="default: %(default)s"
    )
    args = parser.parse_args(argv)
    if args.question is None and not args.show_graph:
        parser.error("a question is required (or use --show-graph)")
    return args


def short(text: str, limit: int = 160) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def print_trace(result: AgentResult, out: TextIO) -> None:
    for step in result.steps:
        print(
            f"\n── step {step.number} ({step.input_tokens} in / {step.output_tokens} out tokens)",
            file=out,
        )
        if step.text and step.tool_runs:
            print(f"   says: {short(step.text)}", file=out)
        for run in step.tool_runs:
            mark = "✓" if run.ok else "✗"
            print(f"   {mark} {run.name}({run.arguments})", file=out)
            print(f"     → {short(run.output)}", file=out)
        if not step.tool_runs:
            print("   replies (no tool calls, so the loop stops)", file=out)
    print(
        f"\n══ stop reason: {result.stop_reason} · "
        f"{len(result.steps)} model call{'' if len(result.steps) == 1 else 's'} · "
        f"{result.input_tokens} in / {result.output_tokens} out tokens\n",
        file=out,
    )
    print(result.answer, file=out)


async def ask(
    args: argparse.Namespace, model: Model, tools: dict[str, Tool], out: TextIO
) -> AgentResult:
    run = run_agent_graph if args.engine == "graph" else run_agent
    result = await run(args.question, model=model, tools=tools, max_steps=args.max_steps)
    print_trace(result, out)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.show_graph:
        print(draw_graph())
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

    async def run() -> None:
        async with StoreClient(settings.store_api_url, store_token) as store:
            await ask(args, model, make_tools(store), sys.stdout)

    try:
        asyncio.run(run())
    except APIError as exc:  # bad key, unknown model, rate limit, network...
        print(f"error: OpenAI refused the request: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

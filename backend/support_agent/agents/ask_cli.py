"""`uv run support-agent-ask "Where is ORD-10002?"`: ask the hand-written agent, see each step.

Prints every model call: the tools it asked for, what they returned, and the tokens used,
then the final answer. Needs OPENAI_API_KEY in .env.
"""

import argparse
import asyncio
import io
import sys
from typing import TextIO

from openai import APIError, AsyncOpenAI

from support_agent.agents.hand_loop import AgentResult, Model, OpenAIModel, run_agent
from support_agent.config import settings


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="support-agent-ask", description=__doc__.split("\n")[0])
    parser.add_argument("question", help="what the customer asks, in quotes")
    parser.add_argument("--model", default=settings.openai_model, help="default: %(default)s")
    parser.add_argument(
        "--max-steps", type=int, default=settings.agent_max_steps, help="default: %(default)s"
    )
    return parser.parse_args(argv)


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


async def ask(args: argparse.Namespace, model: Model, out: TextIO) -> AgentResult:
    result = await run_agent(args.question, model=model, max_steps=args.max_steps)
    print_trace(result, out)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if settings.openai_api_key is None:
        print("error: OPENAI_API_KEY is not set (add it to the repo's .env)", file=sys.stderr)
        return 1
    # Windows falls back to the old cp1252 encoding when output is piped or redirected,
    # which can't print "─", "✓" or "₹". Always write UTF-8.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    client = AsyncOpenAI(api_key=settings.openai_api_key.get_secret_value(), timeout=60)
    try:
        asyncio.run(ask(args, OpenAIModel(client, args.model), sys.stdout))
    except APIError as exc:  # bad key, unknown model, rate limit, network...
        print(f"error: OpenAI refused the request: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

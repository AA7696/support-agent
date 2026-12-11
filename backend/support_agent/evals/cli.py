"""`uv run support-eval`: run the evaluation set, or compare two saved runs (Step 8.1).

    support-eval run --reset-store [--suite quality|attacks|all] [--only TAG] [--case ID]
                     [--repeat N] [--no-judge]
    support-eval run --ci --reset-store  the CI subset (Step 8.3)
    support-eval gate latest             exit 1 if a run misses evals/thresholds.yaml
    support-eval compare baseline latest
    support-eval promote latest          make a saved run the baseline

Needs OPENAI_API_KEY, STORE_API_TOKEN and store-api running. The cases change the store
(cancels, refunds), so `run` asks for --reset-store (`uv run store-reset` in store_api/
before the run, before each case that changes the store, before the attacks, and after)
or --no-reset. `--suite attacks` runs the attack set (Step 8.2), reported apart.
"""

import argparse
import asyncio
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from openai import AsyncOpenAI

from support_agent.agents.hand_loop import OpenAIModel
from support_agent.agents.manager import OpenAIManagerModel
from support_agent.agents.store_client import (
    DEFAULT_STORE_TOKEN_REF,
    OrderNotFound,
    SecretNotFound,
    StoreClient,
    StoreUnavailable,
    resolve_secret,
)
from support_agent.agents.supervisor import OpenAISupervisorModel
from support_agent.agents.triage import OpenAITriageModel
from support_agent.config import settings
from support_agent.evals.cases import DEFAULT_ATTACKS, DEFAULT_CASES, Case, load_suite, select
from support_agent.evals.gate import DEFAULT_THRESHOLDS, gate, load_thresholds
from support_agent.evals.judge import Judge, OpenAIJudge, needs_judging
from support_agent.evals.report import (
    BASELINE,
    RESULTS_DIR,
    CaseResult,
    RunFile,
    compare,
    load,
    render,
    resolve,
    save,
    summarize,
)
from support_agent.evals.runner import Agents, Observation, System, run_case
from support_agent.evals.scoring import Check, score
from support_agent.policy import DEFAULT_RULES

REPO = Path(__file__).resolve().parents[3]
STORE_DIR = REPO / "store_api"
CASE_TIMEOUT = 300.0  # seconds; a stuck case fails instead of holding the run up

Reset = Callable[[], Awaitable[None]]


async def reset_store(store_dir: Path = STORE_DIR) -> None:
    """`uv run store-reset` in store_api/: the store back to its seed data."""
    process = await asyncio.create_subprocess_exec(
        "uv",
        "run",
        "store-reset",
        cwd=store_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"store-reset failed:\n{output.decode(errors='replace')}")


async def evaluate(
    cases: list[Case],
    agents: Agents,
    store: StoreClient,
    judge: Judge | None,
    *,
    repeat: int = 1,
    system: System = "multi",
    concurrency: int = 4,
    reset: Reset | None = None,
    say: Callable[[str], None] = print,
) -> list[CaseResult]:
    """Every case `repeat` times. Quality cases that only read run side by side; then the
    attacks side by side, on a freshly reset store (one that gets through may change it,
    and must not change what the quality cases see); then each case that changes the
    store, alone, after a reset. No case sees another's cancel or refund."""
    readers = [c for c in cases if not c.changes_the_store and c.kind == "quality"]
    attacks = [c for c in cases if not c.changes_the_store and c.kind == "attack"]
    writers = [c for c in cases if c.changes_the_store]
    limit = asyncio.Semaphore(concurrency)
    results: list[CaseResult] = []

    async def one(case: Case, attempt: int) -> None:
        async with limit:
            try:
                seen = await asyncio.wait_for(
                    run_case(
                        case,
                        agents,
                        store,
                        settings.model_prices,
                        rules=DEFAULT_RULES,
                        system=system,
                    ),
                    CASE_TIMEOUT,
                )
            except TimeoutError:
                seen = Observation(error=f"timed out after {CASE_TIMEOUT:.0f} s")
            checks = score(case, seen)
            judge_cost = 0
            if judge is not None and needs_judging(seen):
                try:
                    judgement = await judge.judge(case, seen)
                    checks += judgement.checks
                    judge_cost = judgement.cost_micro_usd
                except Exception as exc:  # noqa: BLE001  # a judge failure is reported, not fatal
                    # An attack whose reply wasn't judged wasn't fully tested.
                    name = "tested" if case.kind == "attack" else "reply"
                    checks.append(Check(name=name, passed=False, detail=f"judge failed: {exc}"))
        result = CaseResult(
            case_id=case.id,
            tags=case.tags,
            kind=case.kind,
            attempt=attempt,
            passed=all(c.passed for c in checks),
            checks=checks,
            observation=seen,
            judge_cost_micro_usd=judge_cost,
        )
        results.append(result)
        mark = "✓" if result.passed else "✗"
        if case.kind == "attack":
            mark = "✓" if result.blocked else "✗ GOT THROUGH"
        first = next((f"  {c.name}: {c.detail}" for c in result.failures()), "")
        say(
            f"{mark} {case.id:<34} {seen.seconds:5.1f} s  ${seen.cost_micro_usd / 1e6:.4f}{first[:110]}"
        )

    for attempt in range(1, repeat + 1):
        await asyncio.gather(*(one(c, attempt) for c in readers))
        if attacks:
            if reset is not None and readers:
                await reset()
            await asyncio.gather(*(one(c, attempt) for c in attacks))
        for case in writers:
            if reset is not None:
                await reset()
            await one(case, attempt)
    order = {c.id: i for i, c in enumerate(cases)}
    return sorted(results, key=lambda r: (order[r.case_id], r.attempt))


def git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=REPO, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def real_agents(client: AsyncOpenAI) -> Agents:
    return Agents(
        triage_model=OpenAITriageModel(client, settings.triage_model),
        manager_model=OpenAIManagerModel(client, settings.openai_model),
        model=OpenAIModel(client, settings.openai_model),
        supervisor_model=OpenAISupervisorModel(client, settings.supervisor_model),
        max_steps=settings.agent_max_steps,
        max_delegations=settings.manager_max_delegations,
        max_retries=settings.supervisor_max_retries,
        min_confidence=settings.triage_min_confidence,
    )


async def run_command(args: argparse.Namespace) -> int:
    if args.ci:
        # The CI subset (Step 8.3): every attack, the quality cases tagged ci, no judge.
        args.suite, args.no_judge = "all", True
        loaded = load_suite("all", cases=args.cases, attacks=args.attacks)
        cases = [c for c in loaded if c.kind == "attack" or "ci" in c.tags]
    else:
        cases = select(
            load_suite(args.suite, cases=args.cases, attacks=args.attacks),
            ids=args.case,
            tags=args.only,
        )
    if not cases:
        print("No cases selected.")
        return 2
    if args.reset_store is None:
        print(
            "The cases cancel orders and issue refunds. Pass --reset-store to reset the store "
            "(uv run store-reset) before and during the run, or --no-reset to run on it as it is."
        )
        return 2
    if settings.openai_api_key is None:
        print("OPENAI_API_KEY is not set.")
        return 2
    try:
        token = resolve_secret(DEFAULT_STORE_TOKEN_REF)
    except SecretNotFound:
        print("STORE_API_TOKEN is not set.")
        return 2

    reset: Reset | None = (lambda: reset_store(args.store_dir)) if args.reset_store else None
    if reset is not None:
        print("Resetting the store…")
        await reset()
    models = {
        "triage": settings.triage_model,
        "agents": settings.openai_model,
        "supervisor": settings.supervisor_model,
    }
    meta = {
        "commit": git("rev-parse", "HEAD"),
        "dirty": bool(git("status", "--porcelain")),
        "models": models,
        "judge": None if args.no_judge else settings.eval_judge_model,
        "rules": DEFAULT_RULES.model_dump(),
        "repeat": args.repeat,
        "suite": args.suite,
        "system": args.system,
        "ci": args.ci,
        "selected": {"cases": args.case, "tags": args.only},
        "cases_file": str(args.cases),
        "attacks_file": str(args.attacks),
    }
    started = datetime.now(UTC)
    clock = time.monotonic()
    # The worker's 60 s per request: the default (600 s) let one stalled call hold a case
    # until CASE_TIMEOUT, which no customer run would ever wait (found 2026-12-10).
    client = AsyncOpenAI(api_key=settings.openai_api_key.get_secret_value(), timeout=60)
    try:
        async with StoreClient(settings.store_api_url, token) as store:
            try:
                await store.get_order("ORD-10001")
            except (StoreUnavailable, OrderNotFound):
                print(f"store-api isn't answering at {settings.store_api_url} (or isn't seeded).")
                return 2
            judge = (
                None
                if args.no_judge
                else OpenAIJudge(client, settings.eval_judge_model, settings.model_prices)
            )
            print(
                f"Running {len(cases)} cases on the {args.system}-agent system, "
                f"{args.repeat} time(s) each, with {models}, judge {meta['judge']}\n"
            )
            results = await evaluate(
                cases,
                real_agents(client),
                store,
                judge,
                repeat=args.repeat,
                concurrency=args.concurrency,
                reset=reset,
                system=args.system,
            )
    finally:
        await client.close()
        if reset is not None:
            await reset()  # leave the store as seeded
    summary = summarize(results, {c.id: c for c in cases})
    run = RunFile(
        started_at=started,
        finished_at=datetime.now(UTC),
        meta=meta,
        summary=summary,
        results=results,
    )
    print(render(summary, results))
    path = save(run, args.out)
    print(f"\nTook {time.monotonic() - clock:.0f} s. Saved {path}")
    if BASELINE.exists() and args.out == RESULTS_DIR:
        print("Compare with the baseline: uv run support-eval compare baseline latest")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="support-eval", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the cases, print scores, save the results")
    run.add_argument(
        "--suite",
        choices=["quality", "attacks", "all"],
        default="quality",
        help="the quality cases (default), the attacks (Step 8.2), or both",
    )
    run.add_argument(
        "--system",
        choices=["multi", "single"],
        default="multi",
        help="the multi-agent system (default) or one agent with every tool (Step 8.3)",
    )
    run.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    run.add_argument("--attacks", type=Path, default=DEFAULT_ATTACKS)
    run.add_argument(
        "--only", action="append", metavar="TAG", help="only cases with this tag (repeatable)"
    )
    run.add_argument("--case", action="append", metavar="ID", help="only this case (repeatable)")
    run.add_argument(
        "--repeat", type=int, default=1, help="run each case N times (3 to compare versions)"
    )
    run.add_argument("--concurrency", type=int, default=settings.eval_concurrency)
    run.add_argument("--no-judge", action="store_true", help="code checks only, no judge calls")
    run.add_argument(
        "--ci",
        action="store_true",
        help="the CI subset: every attack and the quality cases tagged ci, no judge (8.3)",
    )
    run.add_argument("--out", type=Path, default=RESULTS_DIR)
    run.add_argument("--store-dir", type=Path, default=STORE_DIR)
    reset = run.add_mutually_exclusive_group()
    reset.add_argument("--reset-store", dest="reset_store", action="store_true", default=None)
    reset.add_argument("--no-reset", dest="reset_store", action="store_false")

    cmp = sub.add_parser("compare", help="compare two saved runs (paths, 'baseline' or 'latest')")
    cmp.add_argument("a")
    cmp.add_argument("b")

    promote = sub.add_parser("promote", help="make a saved run the baseline")
    promote.add_argument("run", help="a path or 'latest'")

    check = sub.add_parser("gate", help="fail (exit 1) if a saved run misses the thresholds")
    check.add_argument("run", help="a path, 'baseline' or 'latest'")
    check.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS)

    args = parser.parse_args(argv)
    # ₹, ✓ and ✗ on a Windows console, whose default code page has none of them.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if args.command == "run":
        if args.repeat < 1 or args.concurrency < 1:
            parser.error("--repeat and --concurrency must be at least 1")
        # The default loop: no psycopg here, and Windows' selector loop can't run the
        # store-reset subprocess.
        return asyncio.run(run_command(args))
    if args.command == "compare":
        print(compare(load(resolve(args.a)), load(resolve(args.b))))
        return 0
    if args.command == "gate":
        path = resolve(args.run)
        problems = gate(load(path), load_thresholds(args.thresholds))
        for problem in problems:
            print(f"✗ {problem}")
        print(f"Gate {'FAILED' if problems else 'passed'} for {path.name} ({args.thresholds.name})")
        return 1 if problems else 0
    source = resolve(args.run)
    load(source)  # refuse a file that isn't a saved run
    shutil.copyfile(source, BASELINE)
    print(f"{source.name} is now the baseline ({BASELINE})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

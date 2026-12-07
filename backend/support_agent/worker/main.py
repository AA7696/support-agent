"""The worker process: `uv run support-worker` (Step 5.1).

A second entry point into the same package as the api (D-015), with no HTTP. It checks
that it can reach everything it needs, then loops: long-poll the queue for one job, handle
it (worker/jobs.py), repeat. One job at a time; to do more at once, run more workers, as
ECS will in Phase 9.

Ctrl+C (or SIGTERM, which ECS sends before stopping a task) asks it to stop: it finishes
the job in hand, then exits. A long poll in progress has to end first (up to
SQS_WAIT_SECONDS). A second Ctrl+C stops it at once; the job in hand then simply comes
back after its visibility timeout, which is exactly what the claim in jobs.py expects.
"""

import asyncio
import logging
import signal
import sys
from datetime import timedelta
from types import FrameType

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from openai import AsyncOpenAI
from sqlalchemy import make_url

from support_agent.checkpoints import missing_migrations, open_checkpointer
from support_agent.config import settings
from support_agent.db.health import database_is_reachable
from support_agent.db.session import SessionFactory, engine
from support_agent.events import RedisEvents
from support_agent.queue import JobQueue, SqsQueue, default_queue
from support_agent.worker.jobs import JobHandler
from support_agent.worker.runner import GraphRunner

logger = logging.getLogger("support_agent.worker")

QUEUE_DOWN_PAUSE = 5.0  # seconds to wait before polling again when the queue doesn't answer


async def startup_check(queue: SqsQueue) -> list[str]:
    """Everything that must work before taking jobs. Returns the problems found."""
    problems = []
    url = make_url(settings.database_url)
    if not await database_is_reachable(engine):
        problems.append(f"database {url.database!r} at {url.host}:{url.port} is unreachable")
    if not await queue.is_reachable():
        problems.append(f"queue {settings.sqs_queue_url} is unreachable")
    if settings.openai_api_key is None:
        problems.append("OPENAI_API_KEY is not set (add it to the repo's .env)")
    return problems


async def checkpoint_problems(saver: AsyncPostgresSaver) -> list[str]:
    """The checkpoint tables must have every migration this version of the library expects
    (Step 5.2). Checked once the database is known to answer."""
    missing = await missing_migrations(saver)
    if missing:
        return [
            f"the checkpoint tables lack {missing} migration(s): run `uv run alembic upgrade head`"
        ]
    return []


async def redis_warning(events: RedisEvents) -> None:
    """Redis carries only live updates (Step 5.3), so the worker starts without it: the
    replies are still saved, nobody watching sees them arrive live."""
    if not await events.is_reachable():
        print(
            f"Worker: warning: Redis at {settings.redis_url} is unreachable; "
            "runs go on, but without live updates",
            file=sys.stderr,
            flush=True,
        )


async def serve(handler: JobHandler, queue: JobQueue, stop: asyncio.Event) -> None:
    """Take jobs until `stop` is set. A failure in one job never stops the loop."""
    while not stop.is_set():
        try:
            batch = await queue.receive(wait_seconds=settings.sqs_wait_seconds)
        except Exception:
            logger.exception("Couldn't receive from the queue; trying again shortly")
            try:
                await asyncio.wait_for(stop.wait(), QUEUE_DOWN_PAUSE)
            except TimeoutError:
                pass
            continue
        for received in batch:
            try:
                await handler.handle(received)
            except Exception:  # e.g. the database went away: the job comes back later
                logger.exception("Handling message %s failed", received.message_id)


def stop_on_signals(stop: asyncio.Event) -> None:
    """First Ctrl+C or SIGTERM: finish the current job, then stop. Second: stop now."""
    loop = asyncio.get_running_loop()

    def request_stop(signum: int, _: FrameType | None) -> None:
        print("Worker: stopping after the current job (Ctrl+C again to stop now)", flush=True)
        loop.call_soon_threadsafe(stop.set)
        signal.signal(signal.SIGINT, signal.default_int_handler)

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)


async def run() -> int:
    queue = default_queue()
    events = RedisEvents.from_settings()
    try:
        problems = await startup_check(queue)
        if problems:
            return report(problems)
        assert settings.openai_api_key is not None
        async with (
            open_checkpointer() as saver,
            AsyncOpenAI(api_key=settings.openai_api_key.get_secret_value(), timeout=60) as client,
        ):
            if problems := await checkpoint_problems(saver):
                return report(problems)
            await redis_warning(events)
            handler = JobHandler(
                queue=queue,
                sessions=SessionFactory,
                run_agents=GraphRunner(client, saver),
                max_receives=settings.sqs_max_receives,
                stale_after=timedelta(seconds=settings.sqs_visibility_timeout / 2),
                events=events,
            )
            stop = asyncio.Event()
            stop_on_signals(stop)
            print(f"Worker: waiting for jobs on {settings.sqs_queue_url}", flush=True)
            await serve(handler, queue, stop)
        print("Worker: stopped.")
        return 0
    finally:
        await events.aclose()
        await engine.dispose()


def report(problems: list[str]) -> int:
    for problem in problems:
        print(f"Worker: {problem}", file=sys.stderr)
    return 1


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    sys.exit(asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop))


if __name__ == "__main__":
    main()

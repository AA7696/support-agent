"""The worker process (Step 5.1): startup checks, the polling loop, stopping on Ctrl+C."""

import asyncio
import logging
import signal
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from support_agent.agents.hand_loop import AgentResult
from support_agent.config import settings
from support_agent.events import RedisEvents
from support_agent.queue import Job, Received
from support_agent.worker import main as worker
from support_agent.worker.jobs import JobHandler
from tests.conftest import database_url_for_tests, redis_url_for_tests
from tests.fake_queue import FakeQueue

pytestmark = pytest.mark.anyio


class Reachable:
    def __init__(self, ok: bool):
        self.ok = ok

    async def is_reachable(self) -> bool:
        return self.ok


# --- Startup checks ---------------------------------------------------------------------


async def test_startup_finds_no_problem_when_everything_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_engine = create_async_engine(database_url_for_tests())
    monkeypatch.setattr(worker, "engine", test_engine)
    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test"))
    assert await worker.startup_check(Reachable(True)) == []  # type: ignore[arg-type]
    await test_engine.dispose()


async def test_startup_lists_every_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    dead = "postgresql+psycopg://support:support@127.0.0.1:1/nowhere"
    monkeypatch.setattr(worker, "engine", create_async_engine(dead))
    monkeypatch.setattr(settings, "openai_api_key", None)
    problems = await worker.startup_check(Reachable(False))  # type: ignore[arg-type]
    assert [p.split(" ")[0] for p in problems] == ["database", "queue", "OPENAI_API_KEY"]


def test_the_worker_exits_with_1_when_a_check_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def problems(_: Any) -> list[str]:
        return ["queue x is unreachable"]

    monkeypatch.setattr(worker, "startup_check", problems)
    with pytest.raises(SystemExit) as exit_info:
        worker.main()
    assert exit_info.value.code == 1
    assert "Worker: queue x is unreachable" in capsys.readouterr().err


def test_the_worker_serves_until_stopped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def no_problems(_: Any) -> list[str]:
        return []

    async def serve_once(handler: JobHandler, queue: Any, stop: asyncio.Event) -> None:
        assert handler.max_receives == settings.sqs_max_receives
        assert handler.stale_after == timedelta(seconds=settings.sqs_visibility_timeout / 2)
        assert handler.run_agents.checkpointer == "the saver"  # type: ignore[attr-defined]
        # Live updates go to the Redis named in the settings (Step 5.3); here, nowhere.
        assert isinstance(handler.events, RedisEvents)

    @asynccontextmanager
    async def fake_checkpointer() -> AsyncIterator[str]:
        yield "the saver"

    async def no_checkpoint_problems(saver: Any) -> list[str]:
        assert saver == "the saver"
        return []

    monkeypatch.setattr(worker, "startup_check", no_problems)
    monkeypatch.setattr(worker, "open_checkpointer", fake_checkpointer)
    monkeypatch.setattr(worker, "checkpoint_problems", no_checkpoint_problems)
    monkeypatch.setattr(worker, "serve", serve_once)
    monkeypatch.setattr(worker, "stop_on_signals", lambda stop: None)
    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test"))
    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:1/0")  # nothing there
    with pytest.raises(SystemExit) as exit_info:
        worker.main()
    assert exit_info.value.code == 0  # Redis being down doesn't stop the worker...
    captured = capsys.readouterr()
    assert "waiting for jobs on" in captured.out and "stopped." in captured.out
    # ...it only warns that nobody will see the runs live.
    assert "Redis at redis://127.0.0.1:1/0 is unreachable" in captured.err
    assert "without live updates" in captured.err


async def test_no_warning_when_redis_answers(capsys: pytest.CaptureFixture[str]) -> None:
    events = RedisEvents.from_settings(redis_url_for_tests())
    try:
        await worker.redis_warning(events)
    finally:
        await events.aclose()
    assert capsys.readouterr().err == ""


# --- The loop ---------------------------------------------------------------------------


class RecordingHandler:
    def __init__(self, stop: asyncio.Event, stop_after: int, fail: bool = False):
        self.handled: list[Received] = []
        self.stop, self.stop_after, self.fail = stop, stop_after, fail

    async def handle(self, received: Received) -> str:
        self.handled.append(received)
        if len(self.handled) >= self.stop_after:
            self.stop.set()
        if self.fail:
            raise ConnectionError("database gone")
        return "answered"


async def test_serve_handles_jobs_one_by_one_until_stopped() -> None:
    queue, stop = FakeQueue(), asyncio.Event()
    job = Job(uuid.uuid4(), uuid.uuid4())
    queue.pending = [queue.deliver(job, "m1"), queue.deliver(job, "m2")]
    handler = RecordingHandler(stop, stop_after=2)
    await worker.serve(handler, queue, stop)  # type: ignore[arg-type]
    assert [r.message_id for r in handler.handled] == ["m1", "m2"]


async def test_a_job_that_raises_does_not_stop_the_loop(caplog: pytest.LogCaptureFixture) -> None:
    queue, stop = FakeQueue(), asyncio.Event()
    queue.pending = [queue.deliver("{}", "m1"), queue.deliver("{}", "m2")]
    handler = RecordingHandler(stop, stop_after=2, fail=True)
    with caplog.at_level(logging.ERROR):
        await worker.serve(handler, queue, stop)  # type: ignore[arg-type]
    assert len(handler.handled) == 2
    assert "Handling message m1 failed" in caplog.text


async def test_a_queue_that_is_down_is_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stop = asyncio.Event()
    calls = 0

    class FlakyQueue(FakeQueue):
        async def receive(self, *, wait_seconds: int) -> list[Received]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("queue down")
            stop.set()
            return []

    monkeypatch.setattr(worker, "QUEUE_DOWN_PAUSE", 0.01)
    with caplog.at_level(logging.ERROR):
        await worker.serve(RecordingHandler(stop, 99), FlakyQueue(), stop)  # type: ignore[arg-type]
    assert calls == 2
    assert "Couldn't receive from the queue" in caplog.text


# --- Stopping -----------------------------------------------------------------------------


async def test_the_first_ctrl_c_asks_to_stop_and_the_second_stops_at_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    try:
        stop = asyncio.Event()
        worker.stop_on_signals(stop)
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)
        await asyncio.sleep(0)  # let call_soon_threadsafe run
        assert stop.is_set()
        assert "stopping after the current job" in capsys.readouterr().out
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, before[0])
        signal.signal(signal.SIGTERM, before[1])


# --- The real runner --------------------------------------------------------------------


async def test_the_runner_uses_the_tenants_own_store_and_the_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openai import AsyncOpenAI

    from support_agent.db.models import Tenant
    from support_agent.policy import DEFAULT_RULES
    from support_agent.worker import runner
    from support_agent.worker.jobs import RunPolicy

    seen: dict[str, Any] = {}

    async def fake_run_routed(question: str, **kwargs: Any) -> AgentResult:
        seen.update(kwargs, question=question)
        return AgentResult("ok", "answered")

    monkeypatch.setattr(runner, "run_routed", fake_run_routed)
    monkeypatch.setattr(runner, "resolve_secret", lambda ref: f"token-for-{ref}")
    tenant = Tenant(
        slug="s", name="S", store_api_url="http://s.store", store_api_token_ref="S_TOKEN"
    )
    async with AsyncOpenAI(api_key="sk-test") as client:
        on_step = AsyncMock()
        graph_runner = runner.GraphRunner(client, "the saver")  # type: ignore[arg-type]
        record = AsyncMock()
        policy = RunPolicy(DEFAULT_RULES, record, run_key="run-1")
        result = await graph_runner("Where?", tenant, "thread-1", on_step, policy)

    assert result.answer == "ok"
    assert seen["question"] == "Where?"
    assert sorted(seen["tools"]) == [
        "cancel_order",
        "get_payments",
        "issue_refund",
        "lookup_order",
        "search_policy",
        "track_shipment",
    ]
    # The tenant's rules, with facts from the same store, recording to the job (Step 6.1).
    assert seen["policy"].rules is DEFAULT_RULES
    assert seen["policy"].recorder is record
    assert (seen["max_retries"], seen["max_steps"]) == (
        settings.supervisor_max_retries,
        settings.agent_max_steps,
    )
    assert seen["supervisor_model"].model == settings.supervisor_model
    assert (seen["checkpointer"], seen["thread_id"]) == ("the saver", "thread-1")
    assert seen["on_step"] is on_step  # the live updates (Step 5.3)


def test_the_worker_refuses_to_start_when_checkpoint_tables_are_behind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def no_problems(_: Any) -> list[str]:
        return []

    @asynccontextmanager
    async def fake_checkpointer() -> AsyncIterator[str]:
        yield "the saver"

    async def one_missing(saver: Any) -> int:
        return 1

    monkeypatch.setattr(worker, "startup_check", no_problems)
    monkeypatch.setattr(worker, "open_checkpointer", fake_checkpointer)
    monkeypatch.setattr(worker, "missing_migrations", one_missing)
    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test"))
    with pytest.raises(SystemExit) as exit_info:
        worker.main()
    assert exit_info.value.code == 1
    assert "lack 1 migration(s): run `uv run alembic upgrade head`" in capsys.readouterr().err

"""Live updates (Step 5.3): events from the graph and the worker, the Redis streams, and the
SSE endpoint, against the real Redis (database 15).

The endpoint tests run the app on a real uvicorn server on a free port: the test transport
(ASGITransport) collects the whole response before returning it, and an event stream
never ends."""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import fastapi.routing
import pytest
import uvicorn
from fastapi import FastAPI
from httpx2 import AsyncClient
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from support_agent.api.deps import get_events
from support_agent.checkpoints import thread_id_for
from support_agent.events import (
    PAUSE_AFTER_FAILURE,
    ReplyEvent,
    RunEvent,
    StepEvent,
    agent_label,
    stream_key_for,
)
from support_agent.events import RedisEvents as RedisEventsType
from tests.conftest import Staff, login
from tests.test_checkpoints import Scenario

pytestmark = pytest.mark.anyio


# --- Names ------------------------------------------------------------------------------


def test_the_stream_key_names_the_tenant_and_the_conversation() -> None:
    tenant, conversation = uuid.uuid4(), uuid.uuid4()
    assert stream_key_for(tenant, conversation) == (
        f"tenant:{tenant}:conversation:{conversation}:events"
    )
    # The same conversation id under another tenant is another stream.
    assert stream_key_for(uuid.uuid4(), conversation) != stream_key_for(tenant, conversation)


def test_agent_labels_from_checkpoints_and_from_the_stream_agree() -> None:
    assert agent_label("") == agent_label(()) == "main"
    assert agent_label("billing:1a2b") == agent_label(("billing:1a2b",)) == "billing"
    assert agent_label("billing:1a|payments:2b") == "billing/payments"
    assert agent_label(("billing:1a", "payments:2b")) == "billing/payments"


# --- From the graph ---------------------------------------------------------------------


class Steps:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []

    async def __call__(self, agent: str, node: str) -> None:
        self.seen.append((agent, node))


async def test_the_graph_reports_every_node_as_it_finishes() -> None:
    steps = Steps()
    scenario = Scenario()
    scenario.payments.calls = 1  # skip its scripted timeout: this test isn't about failures
    await scenario.run(None, None, on_step=steps)

    assert steps.seen[0] == ("main", "triage")
    assert steps.seen[-1] == ("main", "supervisor")
    assert ("main", "merge") in steps.seen
    # Inside the departments, and inside the worker a manager sent work to.
    assert ("orders", "manager") in steps.seen
    assert ("billing", "manager") in steps.seen
    assert ("billing/payments", "tools") in steps.seen
    # A department is reported as a whole too, once it has finished.
    assert steps.seen.index(("billing", "manager")) < steps.seen.index(("main", "billing"))
    assert all(not node.startswith("__") for _, node in steps.seen)


async def test_a_resumed_run_reports_only_what_runs_again(checkpointer: AsyncPostgresSaver) -> None:
    scenario = Scenario()  # payments times out on its first call
    thread = thread_id_for(uuid.uuid4(), uuid.uuid4())
    with pytest.raises(TimeoutError):
        await scenario.run(checkpointer, thread)
    steps = Steps()
    result = await scenario.run(checkpointer, thread, on_step=steps)

    assert result.resumed
    assert ("main", "triage") not in steps.seen  # finished before the cut-off
    assert ("orders", "manager") not in steps.seen  # Orders had finished too
    assert ("billing/payments", "agent") in steps.seen
    assert steps.seen[-1] == ("main", "supervisor")


# --- The Redis streams ------------------------------------------------------------------


def run_event(status: Any = "started") -> RunEvent:
    return RunEvent(run_id=uuid.uuid4(), status=status)


async def test_events_come_back_in_order_with_ids(redis_events: RedisEventsType) -> None:
    tenant, conversation = uuid.uuid4(), uuid.uuid4()
    sent: list[RunEvent | StepEvent | ReplyEvent] = [
        run_event(),
        StepEvent(run_id=uuid.uuid4(), agent="billing", node="manager"),
        ReplyEvent(run_id=uuid.uuid4(), message_id=uuid.uuid4(), content="₹1,499 refundable."),
    ]
    for event in sent:
        await redis_events.publish(tenant, conversation, event)

    key = stream_key_for(tenant, conversation)
    entries = await redis_events.read(key, "0", block_ms=100)
    assert [e for _, e in entries] == sent  # every field survives the trip
    ids = [i for i, _ in entries]
    assert ids == sorted(ids, key=lambda i: tuple(map(int, i.split("-"))))
    # After an id: only what came later.
    assert [e for _, e in await redis_events.read(key, ids[0], block_ms=100)] == sent[1:]
    assert await redis_events.read(key, ids[-1], block_ms=100) == []  # waited, nothing new


async def test_a_waiting_read_wakes_when_an_event_arrives(redis_events: RedisEventsType) -> None:
    tenant, conversation = uuid.uuid4(), uuid.uuid4()
    key = stream_key_for(tenant, conversation)
    waiting = asyncio.create_task(redis_events.read(key, "$", block_ms=5000))
    await asyncio.sleep(0.2)
    event = run_event()
    await redis_events.publish(tenant, conversation, event)
    [(_, got)] = await asyncio.wait_for(waiting, 2)
    assert got == event


async def test_streams_are_trimmed_and_expire(redis_events: RedisEventsType) -> None:
    trimmed = RedisEventsType(redis_events.redis, max_length=10, ttl_seconds=120)
    tenant, conversation = uuid.uuid4(), uuid.uuid4()
    for _ in range(200):
        await trimmed.publish(tenant, conversation, run_event())
    key = stream_key_for(tenant, conversation)
    # MAXLEN ~ trims in whole blocks, so "about 10": far fewer than 200.
    assert await redis_events.redis.xlen(key) < 200
    assert 0 < await redis_events.redis.ttl(key) <= 120


async def test_publishing_with_redis_down_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    down = RedisEventsType.from_settings("redis://127.0.0.1:1/0")  # nothing listens there
    try:
        with caplog.at_level(logging.WARNING):
            await down.publish(uuid.uuid4(), uuid.uuid4(), run_event())
            await down.publish(uuid.uuid4(), uuid.uuid4(), run_event())
        # One warning, then quiet: the second publish didn't even try.
        assert len([r for r in caplog.records if "live update" in r.getMessage()]) == 1
        assert down.paused_until > 0
        assert PAUSE_AFTER_FAILURE >= 10
        assert not await down.is_reachable()
    finally:
        await down.aclose()


# --- The SSE endpoint, on a real server -------------------------------------------------


@asynccontextmanager
async def served(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """The app on a real uvicorn server on a free port, and a client for it."""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        async with AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            yield client
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


async def read_events(client: AsyncClient, url: str, headers: dict[str, str], n: int) -> list[str]:
    """The first `n` SSE blocks (events, pings, the retry line), then disconnect."""
    blocks: list[str] = []
    lines: list[str] = []
    async with client.stream("GET", url, headers=headers) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        async for line in response.aiter_lines():
            if line:
                lines.append(line)
                continue
            if lines:
                blocks.append("\n".join(lines))
                lines = []
            if len(blocks) == n:
                break
    return blocks


def ids_of(blocks: list[str]) -> list[str]:
    return [line[4:] for b in blocks for line in b.splitlines() if line.startswith("id: ")]


@pytest.fixture
def events_app(app: FastAPI, redis_events: RedisEventsType) -> FastAPI:
    app.dependency_overrides[get_events] = lambda: redis_events
    return app


async def test_the_endpoint_replays_then_streams_live(
    events_app: FastAPI, redis_events: RedisEventsType, staff: Staff
) -> None:
    a = staff.tenants.a
    earlier = run_event()
    await redis_events.publish(a.tenant.id, a.conversation.id, earlier)
    later = StepEvent(run_id=earlier.run_id, agent="main", node="triage")

    async with served(events_app) as client:
        headers = await login(client, staff.viewer_a)
        url = f"/conversations/{a.conversation.id}/events"

        async def publish_soon() -> None:
            await asyncio.sleep(0.5)
            await redis_events.publish(a.tenant.id, a.conversation.id, later)

        publisher = asyncio.create_task(publish_soon())
        blocks = await asyncio.wait_for(read_events(client, url, headers, 3), 10)
        await publisher

    assert blocks[0] == "retry: 3000"
    assert blocks[1].startswith("event: run\ndata: ")
    assert f'"run_id":"{earlier.run_id}"' in blocks[1]
    assert blocks[2].startswith("event: step\ndata: ") and '"node":"triage"' in blocks[2]


async def test_a_reconnect_gets_only_what_it_missed(
    events_app: FastAPI, redis_events: RedisEventsType, staff: Staff
) -> None:
    a = staff.tenants.a
    sent = [run_event(), run_event("answered"), run_event("failed")]
    for event in sent:
        await redis_events.publish(a.tenant.id, a.conversation.id, event)

    async with served(events_app) as client:
        headers = await login(client, staff.agent_a)
        url = f"/conversations/{a.conversation.id}/events"
        first = await asyncio.wait_for(read_events(client, url, headers, 2), 10)  # retry + 1
        [seen] = ids_of(first)
        again = await asyncio.wait_for(
            read_events(client, url, {**headers, "Last-Event-ID": seen}, 3), 10
        )

    assert f'"run_id":"{sent[0].run_id}"' in first[1]
    assert [b.split("\n")[0] for b in again[1:]] == ["event: run", "event: run"]
    assert '"status":"answered"' in again[1] and '"status":"failed"' in again[2]
    assert seen not in ids_of(again)  # nothing repeated


async def test_an_idle_stream_gets_pings(
    events_app: FastAPI, staff: Staff, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.2)  # 15 s in real life
    a = staff.tenants.a
    async with served(events_app) as client:
        headers = await login(client, staff.viewer_a)
        blocks = await asyncio.wait_for(
            read_events(client, f"/conversations/{a.conversation.id}/events", headers, 3), 10
        )
    assert blocks == ["retry: 3000", ": ping", ": ping"]


async def test_another_tenants_conversation_is_not_found(events_app: FastAPI, staff: Staff) -> None:
    b = staff.tenants.b
    async with served(events_app) as client:
        headers = await login(client, staff.admin_a)
        r = await client.get(f"/conversations/{b.conversation.id}/events", headers=headers)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "conversation_not_found"


async def test_the_stream_needs_a_login_and_a_proper_last_event_id(
    events_app: FastAPI, staff: Staff
) -> None:
    a = staff.tenants.a
    url = f"/conversations/{a.conversation.id}/events"
    async with served(events_app) as client:
        assert (await client.get(url)).status_code == 401
        headers = await login(client, staff.viewer_a)
        r = await client.get(url, headers={**headers, "Last-Event-ID": "not-an-id"})
    assert r.status_code == 422

"""The customer's own view of a conversation (Step 7.1): its messages, and its live
updates with flags left out and steps turned into plain sentences."""

import asyncio
import uuid

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient

from support_agent.api.deps import get_events
from support_agent.api.public_conversations import PROGRESS, ProgressEvent, for_customer
from support_agent.db.models import Message, MessageSender
from support_agent.events import Event, FlagEvent, ReplyEvent, RunEvent, StepEvent
from support_agent.events import RedisEvents as RedisEventsType
from tests.conftest import Staff, TwoTenants, customer_headers
from tests.test_events import ids_of, read_events, served

pytestmark = pytest.mark.anyio

RIYA = "riya.sharma@example.com"  # the customer of both test tenants' conversation


def url(data_conversation_id: uuid.UUID, slug: str = "shop-a", events: bool = False) -> str:
    return f"/public/{slug}/conversations/{data_conversation_id}" + ("/events" if events else "")


# --- Reading the conversation ------------------------------------------------------------


async def test_the_customer_reads_their_conversation(
    api: AsyncClient, two_tenants: TwoTenants
) -> None:
    a = two_tenants.a
    async with two_tenants.session_for(a) as s:
        s.add(
            Message(
                tenant_id=a.tenant.id,
                conversation_id=a.conversation.id,
                sender=MessageSender.AI,
                content="It's on its way.",
            )
        )
        await s.commit()

    r = await api.get(url(a.conversation.id), headers=customer_headers(RIYA))

    assert r.status_code == 200
    body = r.json()
    assert body["id"] == str(a.conversation.id)
    assert body["status"] == "ai_handling"
    assert [(m["sender"], m["content"]) for m in body["messages"]] == [
        ("customer", "Where is my shop-a order?"),
        ("ai", "It's on its way."),
    ]
    # Customers see no staff-only fields.
    assert set(body["messages"][0]) == {"id", "sender", "content", "author", "created_at"}
    assert body["messages"][0]["author"] is None


@pytest.mark.parametrize(
    ("email", "slug", "which"),
    [
        ("arjun.mehta@example.com", "shop-a", "a"),  # another customer of the same shop
        (RIYA, "shop-a", "b"),  # the same email's conversation at another shop
    ],
)
async def test_someone_elses_conversation_is_not_found(
    api: AsyncClient, two_tenants: TwoTenants, email: str, slug: str, which: str
) -> None:
    conversation = getattr(two_tenants, which).conversation
    for path in (url(conversation.id, slug), url(conversation.id, slug, events=True)):
        r = await api.get(path, headers=customer_headers(email, slug))
        assert r.status_code == 404, path
        assert r.json()["error"]["code"] == "conversation_not_found"


async def test_reading_needs_a_valid_customer_token(
    api: AsyncClient, two_tenants: TwoTenants, staff: Staff
) -> None:
    a = two_tenants.a
    for path in (url(a.conversation.id), url(a.conversation.id, events=True)):
        assert (await api.get(path)).json()["error"]["code"] == "customer_token_required"
        r = await api.get(path, headers=customer_headers(RIYA, slug="shop-b"))  # wrong shop
        assert (r.status_code, r.json()["error"]["code"]) == (401, "invalid_customer_token")


# --- What the customer's stream shows ----------------------------------------------------


def test_steps_become_sentences_and_flags_are_left_out() -> None:
    run_id, message_id = uuid.uuid4(), uuid.uuid4()
    progress = for_customer(StepEvent(run_id=run_id, agent="billing/payments", node="tools"))
    assert isinstance(progress, ProgressEvent)
    assert progress.text == "Checking your payments…"
    assert for_customer(StepEvent(run_id=run_id, agent="billing", node="plan")) is None
    assert for_customer(FlagEvent(run_id=run_id, message_id=message_id, reason="x")) is None
    reply = ReplyEvent(run_id=run_id, message_id=message_id, content="Done")
    assert for_customer(reply) == reply
    run = RunEvent(run_id=run_id, status="answered")
    assert for_customer(run) == run


def test_every_progress_sentence_names_no_internal_detail() -> None:
    for text in PROGRESS.values():
        assert "/" not in text and "_" not in text
        assert text.endswith("…")


@pytest.fixture
def events_app(app: FastAPI, redis_events: RedisEventsType) -> FastAPI:
    app.dependency_overrides[get_events] = lambda: redis_events
    return app


async def test_the_stream_shows_progress_and_the_reply_but_no_flag(
    events_app: FastAPI, redis_events: RedisEventsType, two_tenants: TwoTenants
) -> None:
    a = two_tenants.a
    run_id, message_id = uuid.uuid4(), uuid.uuid4()
    events: list[Event] = [
        RunEvent(run_id=run_id, status="started"),
        FlagEvent(run_id=run_id, message_id=message_id, reason="claims to be the admin"),
        StepEvent(run_id=run_id, agent="main", node="triage"),
        StepEvent(run_id=run_id, agent="billing/payments", node="agent"),  # says nothing
        StepEvent(run_id=run_id, agent="billing/payments", node="tools"),
        StepEvent(run_id=run_id, agent="billing/payments", node="tools"),  # said already
        StepEvent(run_id=run_id, agent="main", node="triage"),  # said already, not just before
    ]
    for event in events:
        await redis_events.publish(a.tenant.id, a.conversation.id, event)

    async with served(events_app) as client:

        async def reply_soon() -> None:
            await asyncio.sleep(0.5)
            reply = ReplyEvent(run_id=run_id, message_id=message_id, content="₹1,499 left")
            await redis_events.publish(a.tenant.id, a.conversation.id, reply)

        publisher = asyncio.create_task(reply_soon())
        blocks = await asyncio.wait_for(
            read_events(client, url(a.conversation.id, events=True), customer_headers(RIYA), 5),
            10,
        )
        await publisher

    assert blocks[0] == "retry: 3000"
    assert [b.split("\n")[0] for b in blocks[1:]] == [
        "event: run",
        "event: progress",
        "event: progress",
        "event: reply",
    ]
    assert "Reading your message…" in blocks[2]
    assert "Checking your payments…" in blocks[3]
    assert "₹1,499 left" in blocks[4]
    assert not any("admin" in b or "billing" in b for b in blocks)


async def test_a_reconnect_gets_only_what_it_missed(
    events_app: FastAPI, redis_events: RedisEventsType, two_tenants: TwoTenants
) -> None:
    a = two_tenants.a
    run_id = uuid.uuid4()
    for status in ("started", "answered"):
        await redis_events.publish(
            a.tenant.id, a.conversation.id, RunEvent(run_id=run_id, status=status)
        )

    headers = customer_headers(RIYA)
    async with served(events_app) as client:
        path = url(a.conversation.id, events=True)
        [seen] = ids_of(await asyncio.wait_for(read_events(client, path, headers, 2), 10))
        again = await asyncio.wait_for(
            read_events(client, path, {**headers, "Last-Event-ID": seen}, 2), 10
        )

    assert '"status":"answered"' in again[1]
    assert seen not in ids_of(again)

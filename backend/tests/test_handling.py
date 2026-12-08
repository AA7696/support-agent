"""Staff take over, reply, hand back and resolve (Step 7.3, D-043), and what the worker
does when a conversation is taken over while a run works on it.

Most tests use the rolled-back test database. The two race tests can't: every request
there shares one connection and one transaction, so row locks never wait. They commit
real rows through separate connections instead, and clean up after themselves."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from support_agent.agents.hand_loop import AgentResult
from support_agent.api.app import create_app
from support_agent.api.deps import get_inbox_publisher, get_queue, get_session_factory
from support_agent.api.public_conversations import for_customer
from support_agent.config import settings
from support_agent.db.models import (
    DEFAULT_CUSTOMER_SECRET_REF,
    AgentRun,
    AgentRunStatus,
    Approval,
    ApprovalStatus,
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageSender,
    Tenant,
    User,
    UserRole,
)
from support_agent.db.session import all_tenants_session
from support_agent.events import MessageEvent, inbox_event_for
from support_agent.queue import Job
from tests.conftest import (
    TEST_CUSTOMER_SECRET,
    TEST_JWT_SECRET,
    Staff,
    customer_headers,
    login,
    password_hash,
)
from tests.fake_events import RecordingEvents
from tests.fake_queue import FakeQueue
from tests.test_worker_jobs import FakeAgents, Setup, answered, queued_run

pytestmark = pytest.mark.anyio


@dataclass
class Desk:
    """The api with a recording publisher and a fake queue, and shop-a's conversation."""

    api: AsyncClient
    staff: Staff
    events: RecordingEvents
    queue: FakeQueue

    @property
    def conversation_id(self) -> uuid.UUID:
        return self.staff.tenants.a.conversation.id

    def url(self, action: str) -> str:
        return f"/conversations/{self.conversation_id}/{action}"

    async def conversation(self) -> Conversation:
        async with self.staff.tenants.session_for(self.staff.tenants.a) as s:
            return await s.get_one(Conversation, self.conversation_id)

    async def messages(self) -> list[tuple[str, str]]:
        async with self.staff.tenants.session_for(self.staff.tenants.a) as s:
            rows = await s.scalars(
                select(Message)
                .where(Message.conversation_id == self.conversation_id)
                .order_by(Message.created_at, Message.id)
            )
            return [(m.sender.value, m.content) for m in rows]

    async def set_status(self, status: ConversationStatus, owner: User | None = None) -> None:
        async with self.staff.tenants.session_for(self.staff.tenants.a) as s:
            conversation = await s.get_one(Conversation, self.conversation_id)
            conversation.status = status
            conversation.assigned_user_id = owner.id if owner else None
            await s.commit()


@pytest.fixture
async def desk(app: FastAPI, api: AsyncClient, staff: Staff) -> Desk:
    events, queue = RecordingEvents(), FakeQueue()
    app.dependency_overrides[get_inbox_publisher] = lambda: events
    app.dependency_overrides[get_queue] = lambda: queue
    return Desk(api, staff, events, queue)


def message_events(events: RecordingEvents) -> list[MessageEvent]:
    return [e for _, _, e in events.published if isinstance(e, MessageEvent)]


# --- Take over ---------------------------------------------------------------------------


async def test_taking_over_claims_it_and_tells_the_customer(desk: Desk) -> None:
    agent = desk.staff.agent_a  # named "Agent" in the fixture
    r = await desk.api.post(desk.url("take-over"), headers=await login(desk.api, agent))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "human_handling"
    assert body["assigned_user"] == {"id": str(agent.id), "name": "Agent"}
    assert body["message"]["sender"] == "system"

    conversation = await desk.conversation()
    assert (conversation.status, conversation.assigned_user_id) == (
        ConversationStatus.HUMAN_HANDLING,
        agent.id,
    )
    assert (await desk.messages())[-1] == ("system", "Agent from support joined the chat.")
    [event] = message_events(desk.events)
    assert (event.sender, event.status, event.author) == ("system", "human_handling", None)


async def test_taking_over_twice_changes_nothing(desk: Desk) -> None:
    headers = await login(desk.api, desk.staff.agent_a)
    await desk.api.post(desk.url("take-over"), headers=headers)
    r = await desk.api.post(desk.url("take-over"), headers=headers)
    assert r.status_code == 200
    assert r.json()["message"] is None
    assert len(message_events(desk.events)) == 1


async def test_someone_elses_conversation_cant_be_taken(desk: Desk) -> None:
    await desk.set_status(ConversationStatus.HUMAN_HANDLING, owner=desk.staff.admin_a)
    r = await desk.api.post(
        desk.url("take-over"), headers=await login(desk.api, desk.staff.agent_a)
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "conversation_taken"
    assert "Admin" in r.json()["error"]["message"]


async def test_an_unclaimed_handover_can_be_taken(desk: Desk) -> None:
    # The agents handed it over: human_handling, nobody assigned.
    await desk.set_status(ConversationStatus.HUMAN_HANDLING)
    r = await desk.api.post(
        desk.url("take-over"), headers=await login(desk.api, desk.staff.agent_a)
    )
    assert r.status_code == 200
    assert r.json()["assigned_user"]["id"] == str(desk.staff.agent_a.id)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (ConversationStatus.NEEDS_APPROVAL, "approval_pending"),
        (ConversationStatus.RESOLVED, "conversation_resolved"),
    ],
)
async def test_taking_over_is_refused_while_waiting_or_resolved(
    desk: Desk, status: ConversationStatus, code: str
) -> None:
    await desk.set_status(status)
    r = await desk.api.post(
        desk.url("take-over"), headers=await login(desk.api, desk.staff.agent_a)
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == code


async def test_a_viewer_cant_act_on_conversations(desk: Desk) -> None:
    headers = await login(desk.api, desk.staff.viewer_a)
    for action in ("take-over", "hand-back", "resolve"):
        assert (await desk.api.post(desk.url(action), headers=headers)).status_code == 403
    r = await desk.api.post(desk.url("messages"), json={"content": "Hi"}, headers=headers)
    assert r.status_code == 403


async def test_another_tenants_conversation_doesnt_exist(desk: Desk) -> None:
    headers = await login(desk.api, desk.staff.agent_b)
    r = await desk.api.post(desk.url("take-over"), headers=headers)
    assert r.status_code == 404


# --- Staff replies -----------------------------------------------------------------------


async def test_the_owner_replies_and_the_customer_sees_a_first_name(desk: Desk) -> None:
    async with all_tenants_session(factory=desk.staff.tenants.sessions) as s:
        agent = await s.get_one(User, desk.staff.agent_a.id)
        agent.name = "Asha Rao"
        await s.commit()
    headers = await login(desk.api, desk.staff.agent_a)
    await desk.api.post(desk.url("take-over"), headers=headers)
    r = await desk.api.post(desk.url("messages"), json={"content": " On it! "}, headers=headers)
    assert r.status_code == 200, r.text
    message = r.json()["message"]
    assert (message["sender"], message["content"]) == ("staff", "On it!")
    assert message["author"] == {"id": str(agent.id), "name": "Asha Rao"}  # staff see it all

    joined, replied = message_events(desk.events)
    assert joined.content == "Asha from support joined the chat."
    assert (replied.sender, replied.author, replied.status) == ("staff", "Asha", "human_handling")

    # The customer's history names them by first name only.
    r = await desk.api.get(
        f"/public/shop-a/conversations/{desk.conversation_id}",
        headers=customer_headers("riya.sharma@example.com"),
    )
    assert [(m["sender"], m["author"]) for m in r.json()["messages"]][-1] == ("staff", "Asha")


async def test_only_the_owner_can_reply(desk: Desk) -> None:
    headers = await login(desk.api, desk.staff.agent_a)
    r = await desk.api.post(desk.url("messages"), json={"content": "Hi"}, headers=headers)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "take_over_first"

    await desk.set_status(ConversationStatus.HUMAN_HANDLING, owner=desk.staff.admin_a)
    r = await desk.api.post(desk.url("messages"), json={"content": "Hi"}, headers=headers)
    assert r.json()["error"]["code"] == "conversation_taken"
    assert ("staff", "Hi") not in await desk.messages()


async def test_a_customer_writing_to_a_taken_conversation_gets_no_run(desk: Desk) -> None:
    await desk.set_status(ConversationStatus.HUMAN_HANDLING, owner=desk.staff.agent_a)
    r = await desk.api.post(
        "/public/shop-a/messages",
        json={"conversation_id": str(desk.conversation_id), "content": "Hello?"},
        headers=customer_headers("riya.sharma@example.com"),
    )
    assert r.status_code == 202
    assert r.json()["agent_run_id"] is None
    assert desk.queue.sent == []
    # The staff page hears about it (a message event), the customer's own chat doesn't.
    [event] = message_events(desk.events)
    assert (event.sender, event.content) == ("customer", "Hello?")
    assert for_customer(event) is None


# --- Hand back and resolve ---------------------------------------------------------------


async def test_handing_back_answers_the_customers_unanswered_message(desk: Desk) -> None:
    headers = await login(desk.api, desk.staff.agent_a)
    await desk.api.post(desk.url("take-over"), headers=headers)  # the customer's message waits
    r = await desk.api.post(desk.url("hand-back"), headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["status"], body["assigned_user"]) == ("ai_handling", None)
    assert body["agent_run_id"] is not None
    assert desk.queue.sent == [Job(uuid.UUID(body["agent_run_id"]), desk.staff.tenants.a.tenant.id)]

    async with desk.staff.tenants.session_for(desk.staff.tenants.a) as s:
        run = await s.get_one(AgentRun, uuid.UUID(body["agent_run_id"]))
        trigger = await s.get_one(Message, run.trigger_message_id)
    assert trigger.content == "Where is my shop-a order?"
    assert (await desk.messages())[-1][0] == "system"


async def test_handing_back_after_a_staff_reply_queues_nothing(desk: Desk) -> None:
    headers = await login(desk.api, desk.staff.agent_a)
    await desk.api.post(desk.url("take-over"), headers=headers)
    await desk.api.post(desk.url("messages"), json={"content": "Sorted!"}, headers=headers)
    r = await desk.api.post(desk.url("hand-back"), headers=headers)
    assert r.json()["agent_run_id"] is None
    assert desk.queue.sent == []


async def test_handing_back_doesnt_start_a_second_run(desk: Desk) -> None:
    # A run is still going (it started before the takeover): it answers, not a new one.
    await queued_run(desk.staff.tenants, desk.staff.tenants.a)
    headers = await login(desk.api, desk.staff.agent_a)
    await desk.api.post(desk.url("take-over"), headers=headers)
    r = await desk.api.post(desk.url("hand-back"), headers=headers)
    assert r.json()["agent_run_id"] is None
    assert desk.queue.sent == []


async def test_a_handback_that_cant_be_queued_goes_back_to_a_person(desk: Desk) -> None:
    desk.queue.fail_sends = ConnectionError("queue down")
    headers = await login(desk.api, desk.staff.agent_a)
    await desk.api.post(desk.url("take-over"), headers=headers)
    r = await desk.api.post(desk.url("hand-back"), headers=headers)
    assert r.status_code == 503
    conversation = await desk.conversation()
    assert conversation.status == ConversationStatus.HUMAN_HANDLING
    assert conversation.assigned_user_id is None  # unclaimed: the inbox shows it


async def test_only_the_owner_hands_back(desk: Desk) -> None:
    await desk.set_status(ConversationStatus.HUMAN_HANDLING, owner=desk.staff.admin_a)
    r = await desk.api.post(
        desk.url("hand-back"), headers=await login(desk.api, desk.staff.agent_a)
    )
    assert r.json()["error"]["code"] == "conversation_taken"
    await desk.set_status(ConversationStatus.AI_HANDLING)
    r = await desk.api.post(
        desk.url("hand-back"), headers=await login(desk.api, desk.staff.agent_a)
    )
    assert r.json()["error"]["code"] == "not_with_a_person"


async def test_resolving_closes_it_and_a_new_message_reopens_it(desk: Desk) -> None:
    headers = await login(desk.api, desk.staff.agent_a)
    await desk.api.post(desk.url("take-over"), headers=headers)
    r = await desk.api.post(desk.url("resolve"), headers=headers)
    assert r.status_code == 200
    assert (r.json()["status"], r.json()["assigned_user"]) == ("resolved", None)
    r = await desk.api.post(desk.url("resolve"), headers=headers)
    assert r.json()["error"]["code"] == "conversation_resolved"

    r = await desk.api.post(
        "/public/shop-a/messages",
        json={"conversation_id": str(desk.conversation_id), "content": "One more thing"},
        headers=customer_headers("riya.sharma@example.com"),
    )
    assert r.json()["agent_run_id"] is not None
    assert (await desk.conversation()).status == ConversationStatus.AI_HANDLING


async def test_the_inbox_shows_who_holds_each_conversation(desk: Desk) -> None:
    headers = await login(desk.api, desk.staff.agent_a)
    await desk.api.post(desk.url("take-over"), headers=headers)
    [row] = (await desk.api.get("/conversations?status=human_handling", headers=headers)).json()
    assert row["assigned_user"] == {"id": str(desk.staff.agent_a.id), "name": "Agent"}
    detail = (await desk.api.get(f"/conversations/{desk.conversation_id}", headers=headers)).json()
    assert detail["assigned_user"]["name"] == "Agent"


def test_what_message_events_mean_for_the_customer_and_the_inbox() -> None:
    c = uuid.uuid4()

    def event(sender: Any) -> MessageEvent:
        return MessageEvent(
            message_id=uuid.uuid4(), sender=sender, content="x", status="human_handling"
        )

    assert for_customer(event("staff")) is not None
    assert for_customer(event("system")) is not None
    assert for_customer(event("customer")) is None
    change = inbox_event_for(c, event("staff"))
    assert change is not None
    assert (change.change, change.status) == ("message", "human_handling")


# --- The worker after a takeover --------------------------------------------------------


@pytest.fixture
async def worker(staff: Staff) -> Setup:
    run = await queued_run(staff.tenants, staff.tenants.a)
    return Setup(staff.tenants, FakeQueue(), Job(run.id, staff.tenants.a.tenant.id))


async def take_over_directly(worker: Setup, user: User) -> None:
    async with worker.tenants.session_for(worker.tenants.a) as s:
        conversation = await s.get_one(Conversation, worker.tenants.a.conversation.id)
        conversation.status = ConversationStatus.HUMAN_HANDLING
        conversation.assigned_user_id = user.id
        await s.commit()


class TakeOverMidRun(FakeAgents):
    """A staff member takes over while the agents are still working."""

    def __init__(self, worker: Setup, user: User, result: AgentResult):
        super().__init__(result)
        self.worker, self.user = worker, user

    async def __call__(self, *args: Any, **kwargs: Any) -> AgentResult:
        await take_over_directly(self.worker, self.user)
        return await super().__call__(*args, **kwargs)


async def test_a_run_that_finishes_after_a_takeover_keeps_its_reply(
    worker: Setup, staff: Staff
) -> None:
    events = RecordingEvents()
    agents = TakeOverMidRun(worker, staff.agent_a, answered("It arrives tomorrow."))
    handler = worker.handler(agents, events=events)
    assert await handler.handle(worker.queue.deliver(worker.job)) == "withheld"

    assert await worker.replies() == []  # nothing posted to the customer
    run = await worker.run()
    assert (run.status, run.unsent_reply) == (AgentRunStatus.SUCCEEDED, "It arrives tomorrow.")
    conversation = await worker.conversation()
    assert conversation.assigned_user_id == staff.agent_a.id  # still theirs
    assert events.summary() == ["run started", "run withheld"]
    assert worker.queue.deleted  # the job is done


async def test_a_run_that_pauses_after_a_takeover_leaves_the_status(
    worker: Setup, staff: Staff
) -> None:
    agents = TakeOverMidRun(worker, staff.agent_a, AgentResult("Wait", "waiting_approval"))
    handler = worker.handler(agents)
    assert await handler.handle(worker.queue.deliver(worker.job)) == "waiting_approval"

    assert (await worker.run()).status == AgentRunStatus.WAITING_APPROVAL
    conversation = await worker.conversation()
    assert conversation.status == ConversationStatus.HUMAN_HANDLING  # not needs_approval
    assert await worker.replies() == []  # no holding reply either


# --- Races: real connections, real locks ----------------------------------------------


@dataclass
class Shop:
    tenant: Tenant
    first: User
    second: User
    conversation: Conversation


@pytest.fixture
async def committed(
    engine: AsyncEngine,
) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], Shop]]:
    """A tenant with two agents and a conversation, committed for real, then removed."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    slug = f"race-{uuid.uuid4().hex[:8]}"
    async with all_tenants_session(factory=factory) as s:
        tenant = Tenant(
            slug=slug, name="Race", store_api_url="http://race.internal", store_api_token_ref="X"
        )
        s.add(tenant)
        await s.flush()
        first, second = (
            User(
                tenant_id=tenant.id,
                email=f"{name}@{slug}.example.com",
                name=name.title(),
                role=UserRole.AGENT,
                password_hash=password_hash(),
            )
            for name in ("first", "second")
        )
        customer = Customer(tenant_id=tenant.id, email="c@example.com", name="C")
        conversation = Conversation(tenant_id=tenant.id, customer=customer, subject="race")
        s.add_all([first, second, customer, conversation])
        await s.flush()
        s.add(
            Message(
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                sender=MessageSender.CUSTOMER,
                content="Refund please",
            )
        )
        await s.commit()
    try:
        yield factory, Shop(tenant, first, second, conversation)
    finally:
        async with all_tenants_session(factory=factory) as s:
            t = tenant.id
            await s.execute(delete(Approval).where(Approval.tenant_id == t))
            await s.execute(update(Message).where(Message.tenant_id == t).values(agent_run_id=None))
            await s.execute(delete(AgentRun).where(AgentRun.tenant_id == t))
            await s.execute(delete(Message).where(Message.tenant_id == t))
            await s.execute(delete(Conversation).where(Conversation.tenant_id == t))
            await s.execute(delete(Customer).where(Customer.tenant_id == t))
            await s.execute(delete(User).where(User.tenant_id == t))
            await s.execute(delete(Tenant).where(Tenant.id == t))
            await s.commit()


@pytest.fixture
async def race_api(
    committed: tuple[async_sessionmaker[AsyncSession], Shop], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings, "jwt_secret", SecretStr(TEST_JWT_SECRET))
    monkeypatch.setenv(DEFAULT_CUSTOMER_SECRET_REF, TEST_CUSTOMER_SECRET)
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: committed[0]
    app.dependency_overrides[get_inbox_publisher] = lambda: None
    app.dependency_overrides[get_queue] = lambda: FakeQueue()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_two_staff_taking_over_at_once_one_wins(
    race_api: AsyncClient, committed: tuple[async_sessionmaker[AsyncSession], Shop]
) -> None:
    factory, shop = committed
    first, second = await login(race_api, shop.first), await login(race_api, shop.second)
    url = f"/conversations/{shop.conversation.id}/take-over"
    results = await asyncio.gather(
        race_api.post(url, headers=first), race_api.post(url, headers=second)
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(r for r in results if r.status_code == 200).json()["assigned_user"]["id"]
    async with all_tenants_session(factory=factory) as s:
        conversation = await s.get_one(Conversation, shop.conversation.id)
        joined = await s.scalars(
            select(Message).where(
                Message.conversation_id == shop.conversation.id,
                Message.sender == MessageSender.SYSTEM,
            )
        )
        assert str(conversation.assigned_user_id) == winner
        assert len(list(joined)) == 1  # one "joined the chat", not two


async def test_two_staff_deciding_at_once_one_wins(
    race_api: AsyncClient, committed: tuple[async_sessionmaker[AsyncSession], Shop]
) -> None:
    factory, shop = committed
    async with all_tenants_session(factory=factory) as s:
        run = AgentRun(
            tenant_id=shop.tenant.id,
            conversation_id=shop.conversation.id,
            status=AgentRunStatus.WAITING_APPROVAL,
        )
        s.add(run)
        await s.flush()
        approval = Approval(
            tenant_id=shop.tenant.id,
            conversation_id=shop.conversation.id,
            agent_run_id=run.id,
            agent_name="refund_desk",
            tool_name="issue_refund",
            subject="ORD-1",
            call_id="call-1",
            arguments={"order_id": "ORD-1", "amount_paise": 500000},
            policy_rule="over_refund_limit",
            policy_reason="Over the limit",
        )
        s.add(approval)
        conversation = await s.get_one(Conversation, shop.conversation.id)
        conversation.status = ConversationStatus.NEEDS_APPROVAL
        await s.commit()
    first, second = await login(race_api, shop.first), await login(race_api, shop.second)
    url = f"/approvals/{approval.id}/decision"
    results = await asyncio.gather(
        race_api.post(url, json={"action": "approve"}, headers=first),
        race_api.post(url, json={"action": "reject", "note": "No"}, headers=second),
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    loser = next(r for r in results if r.status_code == 409).json()
    assert loser["error"]["code"] == "approval_decided"
    winner = next(r for r in results if r.status_code == 200).json()
    async with all_tenants_session(factory=factory) as s:
        saved = await s.get_one(Approval, approval.id)
        assert saved.status == ApprovalStatus(winner["status"])  # one decision, the winner's

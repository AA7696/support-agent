"""POST /public/{tenant_slug}/messages (Step 5.1): save, queue, answer 202 at once.

The queue here is the in-memory fake: these tests are about what the route writes and
sends. tests/test_queue_sqs.py covers the real ElasticMQ."""

import uuid
from typing import Any

import pytest
from httpx2 import AsyncClient
from sqlalchemy import select

from support_agent.api import deps
from support_agent.db.models import (
    AgentRun,
    AgentRunStatus,
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageSender,
)
from support_agent.queue import Job
from tests.conftest import Staff, TwoTenants, login
from tests.fake_queue import FakeQueue

pytestmark = pytest.mark.anyio

NEW = {"customer_email": "Arjun.Mehta@Example.com", "customer_name": "Arjun", "content": "Hi!"}


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> FakeQueue:
    fake = FakeQueue()
    monkeypatch.setattr(deps, "default_queue", lambda: fake)
    return fake


async def post(api: AsyncClient, body: dict[str, Any], slug: str = "shop-a") -> Any:
    return await api.post(f"/public/{slug}/messages", json=body)


async def test_a_new_message_is_saved_queued_and_accepted(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants
) -> None:
    r = await post(api, NEW)
    assert r.status_code == 202
    body = r.json()
    run_id, conversation_id = uuid.UUID(body["agent_run_id"]), uuid.UUID(body["conversation_id"])

    # The job holds only ids: the run and its tenant.
    assert queue.sent == [Job(run_id, two_tenants.a.tenant.id)]
    async with two_tenants.session_for(two_tenants.a) as s:
        run = await s.get_one(AgentRun, run_id)
        message = await s.get_one(Message, uuid.UUID(body["message_id"]))
        conversation = await s.get_one(Conversation, conversation_id)
        customer = await s.get_one(Customer, conversation.customer_id)
    assert (run.status, run.trigger_message_id, run.conversation_id) == (
        AgentRunStatus.QUEUED,
        message.id,
        conversation_id,
    )
    assert (message.sender, message.content) == (MessageSender.CUSTOMER, "Hi!")
    assert (customer.email, customer.name) == ("arjun.mehta@example.com", "Arjun")
    assert (conversation.subject, conversation.status) == ("Hi!", ConversationStatus.AI_HANDLING)


async def test_the_same_customer_continues_a_conversation(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants
) -> None:
    first = (await post(api, NEW)).json()
    again = NEW | {"customer_email": "arjun.mehta@example.com", "content": "And ORD-10002?"}
    second = (await post(api, again | {"conversation_id": first["conversation_id"]})).json()

    assert second["conversation_id"] == first["conversation_id"]
    assert len(queue.sent) == 2  # one run per message
    async with two_tenants.session_for(two_tenants.a) as s:
        customers = (await s.scalars(select(Customer).where(Customer.email.like("arjun%")))).all()
    assert len(customers) == 1  # found again by email, case ignored


async def test_a_new_message_without_an_id_starts_a_new_conversation(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants
) -> None:
    first = (await post(api, NEW)).json()
    second = (await post(api, NEW)).json()
    assert first["conversation_id"] != second["conversation_id"]


@pytest.mark.parametrize("whose", ["another customer's", "another tenant's", "made up"])
async def test_only_the_customers_own_conversation_can_be_continued(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants, whose: str
) -> None:
    conversation_id = {
        "another customer's": two_tenants.a.conversation.id,  # Riya's, in shop-a
        "another tenant's": two_tenants.b.conversation.id,
        "made up": uuid.uuid4(),
    }[whose]
    r = await post(api, NEW | {"conversation_id": str(conversation_id)})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "conversation_not_found"
    assert queue.sent == []


async def test_an_unknown_store_is_404(api: AsyncClient, queue: FakeQueue) -> None:
    r = await post(api, NEW, slug="no-such-shop")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "tenant_not_found")


@pytest.mark.parametrize(
    "bad", [{"customer_email": "not-an-email"}, {"content": ""}, {"content": "x" * 4001}]
)
async def test_a_bad_body_is_422(api: AsyncClient, queue: FakeQueue, bad: dict[str, Any]) -> None:
    assert (await post(api, NEW | bad)).status_code == 422


@pytest.mark.parametrize(
    "status", [ConversationStatus.HUMAN_HANDLING, ConversationStatus.NEEDS_APPROVAL]
)
async def test_no_agent_run_while_a_person_handles_the_conversation(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants, status: ConversationStatus
) -> None:
    a = two_tenants.a
    async with two_tenants.session_for(a) as s:
        (await s.get_one(Conversation, a.conversation.id)).status = status
        await s.commit()
    body = {"customer_email": a.customer.email, "conversation_id": str(a.conversation.id)}
    r = await post(api, body | {"content": "Hello?"})

    assert r.status_code == 202
    assert r.json()["agent_run_id"] is None  # saved for the person, no run
    assert queue.sent == []


async def test_a_resolved_conversation_reopens_for_the_agents(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants
) -> None:
    a = two_tenants.a
    async with two_tenants.session_for(a) as s:
        (await s.get_one(Conversation, a.conversation.id)).status = ConversationStatus.RESOLVED
        await s.commit()
    body = {"customer_email": a.customer.email, "conversation_id": str(a.conversation.id)}
    r = await post(api, body | {"content": "One more thing"})

    assert r.json()["agent_run_id"] is not None
    async with two_tenants.session_for(a) as s:
        conversation = await s.get_one(Conversation, a.conversation.id)
    assert conversation.status == ConversationStatus.AI_HANDLING


async def test_a_queue_that_is_down_gives_503_and_a_failed_run(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants
) -> None:
    queue.fail_sends = ConnectionError("queue down")
    r = await post(api, NEW)

    assert (r.status_code, r.json()["error"]["code"]) == (503, "queue_unavailable")
    async with two_tenants.session_for(two_tenants.a) as s:
        run = (await s.scalars(select(AgentRun))).one()
        message = await s.get_one(Message, run.trigger_message_id)
    # The message is kept; the run is failed, not left queued with no job to pick it up.
    assert message.content == "Hi!"
    assert (run.status, run.error) == (
        AgentRunStatus.FAILED,
        "Couldn't queue the run: ConnectionError",
    )


async def test_staff_see_the_run_on_the_conversation(
    api: AsyncClient, queue: FakeQueue, staff: Staff
) -> None:
    a = staff.tenants.a
    body = {"customer_email": a.customer.email, "conversation_id": str(a.conversation.id)}
    accepted = (await post(api, body | {"content": "Where is it?"})).json()

    r = await api.get(
        f"/conversations/{a.conversation.id}", headers=await login(api, staff.agent_a)
    )
    [run] = r.json()["agent_runs"]
    assert (run["id"], run["status"], run["trigger_message_id"]) == (
        accepted["agent_run_id"],
        "queued",
        accepted["message_id"],
    )
    assert (run["started_at"], run["finished_at"], run["error"]) == (None, None, None)

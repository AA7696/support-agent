"""POST /public/{tenant_slug}/messages (Step 5.1): save, queue, answer 202 at once.

The queue here is the in-memory fake: these tests are about what the route writes and
sends. tests/test_queue_sqs.py covers the real ElasticMQ."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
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
from tests.conftest import TEST_CUSTOMER_SECRET, Staff, TwoTenants, customer_headers, login
from tests.fake_queue import FakeQueue

pytestmark = pytest.mark.anyio

NEW = {"customer_email": "Arjun.Mehta@Example.com", "customer_name": "Arjun", "content": "Hi!"}


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> FakeQueue:
    fake = FakeQueue()
    monkeypatch.setattr(deps, "default_queue", lambda: fake)
    return fake


async def post(api: AsyncClient, body: dict[str, Any], slug: str = "shop-a") -> Any:
    """Post as the customer `body` names: their email and name go into a signed customer
    token (Step 6.3), the rest is the body."""
    body = dict(body)
    email, name = body.pop("customer_email"), body.pop("customer_name", None)
    return await api.post(
        f"/public/{slug}/messages", json=body, headers=customer_headers(email, slug, name)
    )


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


@pytest.mark.parametrize("bad", [{"content": ""}, {"content": "x" * 4001}])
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


# --- Who is writing: the customer token (Step 6.3) ---------------------------------------


def token_for(email: str = "arjun@example.com", **overrides: Any) -> str:
    """A customer token with any claim changed or the secret swapped."""
    secret = overrides.pop("secret", TEST_CUSTOMER_SECRET)
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": email,
        "tenant": "shop-a",
        "aud": "customer",
        "iat": now,
        "exp": now + timedelta(minutes=5),
    } | overrides
    return jwt.encode({k: v for k, v in payload.items() if v is not None}, secret, "HS256")


async def post_with(api: AsyncClient, authorization: str | None) -> Any:
    headers = {"Authorization": authorization} if authorization else {}
    return await api.post("/public/shop-a/messages", json={"content": "Hi"}, headers=headers)


async def test_the_customer_comes_from_the_token_not_the_body(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants
) -> None:
    # An email in the body is not even part of the request's shape any more.
    body = {"content": "Hi", "customer_email": "victim@example.com"}
    r = await api.post(
        "/public/shop-a/messages", json=body, headers=customer_headers("Arjun@Example.com")
    )
    assert r.status_code == 202, r.text
    async with two_tenants.session_for(two_tenants.a) as s:
        conversation = await s.get_one(Conversation, uuid.UUID(r.json()["conversation_id"]))
        customer = await s.get_one(Customer, conversation.customer_id)
    assert customer.email == "arjun@example.com"


async def test_no_token_is_401_and_nothing_is_saved(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants
) -> None:
    r = await post_with(api, None)
    assert (r.status_code, r.json()["error"]["code"]) == (401, "customer_token_required")
    async with two_tenants.session_for(two_tenants.a) as s:
        assert (await s.scalars(select(AgentRun))).all() == []
    assert queue.sent == []


@pytest.mark.parametrize(
    "token",
    [
        token_for(secret="someone-else-s-secret-that-is-long-enough-too"),  # forged
        token_for(tenant="shop-b"),  # signed for another shop
        token_for(aud="staff"),  # a staff token's audience
        token_for(exp=datetime.now(UTC) - timedelta(minutes=1)),  # expired
        token_for(exp=datetime.now(UTC) + timedelta(days=2)),  # signed for too long
        token_for(tenant=None),  # a claim missing
        token_for(email="not-an-email"),
        "not.a.token",
    ],
    ids=[
        "forged",
        "other-shop",
        "staff-audience",
        "expired",
        "too-long",
        "no-tenant",
        "bad-email",
        "garbage",
    ],
)
async def test_a_bad_token_is_401(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants, token: str
) -> None:
    r = await post_with(api, f"Bearer {token}")
    assert (r.status_code, r.json()["error"]["code"]) == (401, "invalid_customer_token")
    assert queue.sent == []


async def test_a_staff_token_is_not_a_customer_token(
    api: AsyncClient, queue: FakeQueue, staff: Staff
) -> None:
    headers = await login(api, staff.agent_a)
    r = await api.post("/public/shop-a/messages", json={"content": "Hi"}, headers=headers)
    assert (r.status_code, r.json()["error"]["code"]) == (401, "invalid_customer_token")


async def test_a_tenant_without_a_secret_is_503(
    api: AsyncClient, queue: FakeQueue, two_tenants: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CUSTOMER_TOKEN_SECRET")
    monkeypatch.setattr("support_agent.agents.store_client.dotenv_values", lambda _: {})
    r = await post(api, NEW)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "customer_tokens_unavailable")

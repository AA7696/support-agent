"""GET /conversations and GET /conversations/{id}: the token's tenant sets what's visible."""

import uuid

import pytest
from httpx2 import ASGITransport, AsyncClient

from support_agent.api.app import create_app

from .conftest import Staff, login

pytestmark = pytest.mark.anyio


async def test_list_shows_only_my_tenants_conversations(api: AsyncClient, staff: Staff) -> None:
    a, b = staff.tenants.a, staff.tenants.b
    r_a = await api.get("/conversations", headers=await login(api, staff.agent_a))
    r_b = await api.get("/conversations", headers=await login(api, staff.agent_b))
    assert r_a.status_code == r_b.status_code == 200
    assert [c["id"] for c in r_a.json()] == [str(a.conversation.id)]
    assert [c["id"] for c in r_b.json()] == [str(b.conversation.id)]


async def test_list_item_shape(api: AsyncClient, staff: Staff) -> None:
    r = await api.get("/conversations", headers=await login(api, staff.viewer_a))
    (item,) = r.json()
    assert item["subject"] == "shop-a order"
    assert item["status"] == "ai_handling"
    assert item["customer"] == {
        "id": str(staff.tenants.a.customer.id),
        "email": "riya.sharma@example.com",
        "name": "Riya",
    }


async def test_get_my_conversation_with_messages(api: AsyncClient, staff: Staff) -> None:
    conversation = staff.tenants.a.conversation
    r = await api.get(f"/conversations/{conversation.id}", headers=await login(api, staff.agent_a))
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == str(conversation.id)
    assert [(m["sender"], m["content"]) for m in body["messages"]] == [
        ("customer", "Where is my shop-a order?")
    ]


async def test_cannot_read_another_tenants_conversation(api: AsyncClient, staff: Staff) -> None:
    """Shop-a's admin knows the id of shop-b's conversation: still 404, exactly like an id
    that doesn't exist, so the answer doesn't even confirm the id is real."""
    headers = await login(api, staff.admin_a)
    other_tenants = await api.get(
        f"/conversations/{staff.tenants.b.conversation.id}", headers=headers
    )
    nonexistent = await api.get(f"/conversations/{uuid.uuid4()}", headers=headers)
    assert other_tenants.status_code == nonexistent.status_code == 404
    assert other_tenants.json()["error"]["code"] == "conversation_not_found"
    assert other_tenants.json().keys() == nonexistent.json().keys()


async def test_conversations_need_a_login(api: AsyncClient, staff: Staff) -> None:
    assert (await api.get("/conversations")).status_code == 401
    r = await api.get(f"/conversations/{staff.tenants.a.conversation.id}")
    assert r.status_code == 401


async def test_bad_id_and_limit_are_422(api: AsyncClient, staff: Staff) -> None:
    headers = await login(api, staff.agent_a)
    assert (await api.get("/conversations/not-a-uuid", headers=headers)).status_code == 422
    assert (await api.get("/conversations?limit=0", headers=headers)).status_code == 422
    assert (await api.get("/conversations?limit=101", headers=headers)).status_code == 422


async def test_unknown_path_uses_the_error_shape(api: AsyncClient) -> None:
    r = await api.get("/no-such-thing")
    assert r.status_code == 404
    assert r.json() == {"error": {"code": "not_found", "message": "Not Found"}}
    r = await api.delete("/auth/me")
    assert r.status_code == 405
    assert r.json()["error"]["code"] == "method_not_allowed"


async def test_unexpected_error_is_500_without_details() -> None:
    """A crash answers in the error shape and reveals nothing internal."""
    app = create_app()

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/boom")
    assert r.status_code == 500
    assert r.json() == {"error": {"code": "internal_error", "message": "Something went wrong"}}
    assert "secret" not in r.text

"""The tenant filter (D-018): a tenant's session can never see or change another tenant's rows."""

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from support_agent.db.models import (
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageSender,
    Tenant,
)
from support_agent.db.session import all_tenants_session
from support_agent.db.tenancy import TenantError, scope_session
from tests.conftest import TwoTenants

pytestmark = pytest.mark.anyio


# --- Reads ------------------------------------------------------------------------


async def test_select_sees_only_own_rows(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        conversations = (await s.scalars(select(Conversation))).all()
    assert [c.id for c in conversations] == [two_tenants.a.conversation.id]


async def test_get_by_id_of_another_tenants_row_finds_nothing(two_tenants: TwoTenants) -> None:
    # Even knowing the exact id of shop-b's conversation, shop-a can't load it.
    async with two_tenants.session_for(two_tenants.a) as s:
        assert await s.get(Conversation, two_tenants.b.conversation.id) is None


async def test_filter_by_email_stays_inside_the_tenant(two_tenants: TwoTenants) -> None:
    # Both tenants have riya.sharma@example.com; each session finds only its own.
    async with two_tenants.session_for(two_tenants.b) as s:
        customers = (
            await s.scalars(select(Customer).where(Customer.email == "riya.sharma@example.com"))
        ).all()
    assert [c.id for c in customers] == [two_tenants.b.customer.id]


async def test_joins_are_filtered_on_every_table(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        rows = (
            await s.execute(select(Message.content, Customer.email).join(Message.conversation)
                            .join(Conversation.customer))
        ).all()  # fmt: skip
    assert [content for content, _ in rows] == ["Where is my shop-a order?"]


async def test_relationship_loads_are_filtered(two_tenants: TwoTenants) -> None:
    # Plant a bad row on purpose: a shop-b message pointing at shop-a's conversation.
    # Plain foreign keys allow it; the filter must still keep it out of shop-a's view.
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        s.add(
            Message(
                tenant_id=two_tenants.b.tenant.id,
                conversation_id=two_tenants.a.conversation.id,
                sender=MessageSender.CUSTOMER,
                content="shop-b data in the wrong place",
            )
        )
        await s.commit()

    async with two_tenants.session_for(two_tenants.a) as s:
        conversation = await s.scalar(
            select(Conversation)
            .where(Conversation.id == two_tenants.a.conversation.id)
            .options(selectinload(Conversation.messages))
        )
    assert conversation is not None
    assert [m.content for m in conversation.messages] == ["Where is my shop-a order?"]


async def test_switching_tenants_never_reuses_a_cached_filter(two_tenants: TwoTenants) -> None:
    # SQLAlchemy caches compiled queries; the tenant id must stay a fresh parameter each time.
    for data in [two_tenants.a, two_tenants.b, two_tenants.a, two_tenants.b]:
        async with two_tenants.session_for(data) as s:
            ids = (await s.scalars(select(Conversation.id))).all()
        assert ids == [data.conversation.id]


async def test_counts_are_filtered(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        assert await s.scalar(select(func.count()).select_from(Message)) == 1


async def test_tenants_table_itself_is_not_scoped(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        slugs = set((await s.scalars(select(Tenant.slug))).all())
    assert {"shop-a", "shop-b"} <= slugs


# --- Writes -----------------------------------------------------------------------


async def test_new_rows_get_the_sessions_tenant(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        msg = Message(
            conversation_id=two_tenants.a.conversation.id,
            sender=MessageSender.AI,
            content="It arrives tomorrow.",
        )  # no tenant_id given
        s.add(msg)
        await s.commit()
    assert msg.tenant_id == two_tenants.a.tenant.id


async def test_giving_your_own_tenant_explicitly_is_fine(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        s.add(Customer(tenant_id=two_tenants.a.tenant.id, email="new@example.com"))
        await s.flush()


async def test_editing_your_own_row_is_fine(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        conversation = await s.get(Conversation, two_tenants.a.conversation.id)
        assert conversation is not None
        conversation.status = ConversationStatus.RESOLVED
        await s.commit()
    assert conversation.status == ConversationStatus.RESOLVED


async def test_non_tenant_tables_are_not_checked_on_insert(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        s.add(Tenant(slug="shop-c", name="C", store_api_url="http://c", store_api_token_ref="X"))
        await s.flush()


async def test_inserting_a_row_for_another_tenant_is_refused(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        s.add(Customer(tenant_id=two_tenants.b.tenant.id, email="sneaky@example.com"))
        with pytest.raises(TenantError, match="another tenant"):
            await s.flush()


async def test_moving_a_row_to_another_tenant_is_refused(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        conversation = await s.get(Conversation, two_tenants.a.conversation.id)
        assert conversation is not None
        conversation.tenant_id = two_tenants.b.tenant.id
        with pytest.raises(TenantError, match="move"):
            await s.flush()


async def test_bulk_update_touches_only_own_rows(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        result = await s.execute(
            update(Conversation)
            .values(status=ConversationStatus.RESOLVED)
            .execution_options(synchronize_session=False)
        )
        await s.commit()
    assert result.rowcount == 1  # type: ignore[attr-defined]
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        b = await s.get(Conversation, two_tenants.b.conversation.id)
    assert b is not None and b.status == ConversationStatus.AI_HANDLING


async def test_bulk_delete_touches_only_own_rows(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        await s.execute(delete(Message).execution_options(synchronize_session=False))
        await s.commit()
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        remaining = (await s.scalars(select(Message.content))).all()
    assert remaining == ["Where is my shop-b order?"]


# --- Failing closed -----------------------------------------------------------------


async def test_session_without_a_tenant_cannot_read_tenant_data(
    sessions: async_sessionmaker[AsyncSession], two_tenants: TwoTenants
) -> None:
    async with sessions() as s:  # a raw session: no tenant chosen
        with pytest.raises(TenantError, match="no tenant"):
            await s.scalars(select(Conversation))


async def test_session_without_a_tenant_cannot_write_tenant_data(
    sessions: async_sessionmaker[AsyncSession], two_tenants: TwoTenants
) -> None:
    async with sessions() as s:
        s.add(Customer(tenant_id=two_tenants.a.tenant.id, email="x@example.com"))
        with pytest.raises(TenantError, match="no tenant"):
            await s.flush()


async def test_session_without_a_tenant_can_still_read_tenants(
    sessions: async_sessionmaker[AsyncSession], two_tenants: TwoTenants
) -> None:
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(Tenant)) >= 2  # type: ignore[operator]


async def test_all_tenants_session_sees_everything(two_tenants: TwoTenants) -> None:
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        assert await s.scalar(select(func.count()).select_from(Conversation)) == 2


@pytest.mark.parametrize("all_tenants", [True, False])
async def test_scope_must_be_exactly_one_of_tenant_or_all(
    sessions: async_sessionmaker[AsyncSession], all_tenants: bool, two_tenants: TwoTenants
) -> None:
    tenant_id = two_tenants.a.tenant.id if all_tenants else None  # both given, or neither
    async with sessions() as s:
        with pytest.raises(TenantError, match="either"):
            scope_session(s.sync_session, tenant_id, all_tenants=all_tenants)

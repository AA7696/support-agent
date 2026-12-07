"""The tables: defaults, relationships and the rules the database enforces."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from support_agent.db.models import (
    AgentRun,
    AgentRunStatus,
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageSender,
    PolicyDecision,
    ToolCall,
    ToolCallStatus,
    User,
    UserRole,
)
from support_agent.db.session import all_tenants_session
from tests.conftest import TwoTenants

pytestmark = pytest.mark.anyio


async def test_a_full_agent_run_round_trips(two_tenants: TwoTenants) -> None:
    a = two_tenants.a
    async with two_tenants.session_for(a) as s:
        trigger = await s.scalar(
            select(Message).where(Message.conversation_id == a.conversation.id)
        )
        assert trigger is not None
        run = AgentRun(conversation_id=a.conversation.id, trigger_message_id=trigger.id)
        call = ToolCall(
            agent_run=run,
            agent_name="refund_worker",
            tool_name="issue_refund",
            arguments={"order_number": "ORD-10008", "amount_paise": 54900},
            policy_decision=PolicyDecision.NEEDS_APPROVAL,
        )
        s.add_all([run, call])
        await s.commit()

    async with two_tenants.session_for(a) as s:
        loaded = await s.scalar(
            select(AgentRun).where(AgentRun.id == run.id).options(selectinload(AgentRun.tool_calls))
        )
    assert loaded is not None
    assert loaded.status == AgentRunStatus.QUEUED  # default
    assert (loaded.input_tokens, loaded.output_tokens, loaded.cost_micro_usd) == (0, 0, 0)
    [tool_call] = loaded.tool_calls
    assert tool_call.status == ToolCallStatus.PROPOSED  # default
    assert tool_call.arguments == {"order_number": "ORD-10008", "amount_paise": 54900}  # JSONB
    assert tool_call.result is None


async def test_ids_and_timestamps_are_filled_in(two_tenants: TwoTenants) -> None:
    conversation = two_tenants.a.conversation
    assert conversation.id.version == 4  # random UUID
    assert conversation.created_at.tzinfo is not None  # timezone-aware
    assert conversation.status == ConversationStatus.AI_HANDLING


async def test_column_order_puts_ids_first(two_tenants: TwoTenants) -> None:
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        columns = (
            await s.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'messages' ORDER BY ordinal_position"
                )
            )
        ).all()
    assert columns[:2] == ["id", "tenant_id"]
    # created_at closes the columns the table was created with. Postgres appends columns
    # added by later migrations (ALTER TABLE ADD COLUMN) after it and can't reorder them:
    # agent_run_id came in Step 5.1, the flag columns in Step 6.3.
    assert columns[columns.index("created_at") :] == [
        "created_at",
        "agent_run_id",
        "flag_reason",
        "flagged_at",
    ]


async def test_same_customer_email_allowed_in_two_tenants(two_tenants: TwoTenants) -> None:
    assert two_tenants.a.customer.email == two_tenants.b.customer.email  # set up that way


async def test_customer_email_unique_within_a_tenant(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        s.add(Customer(email="riya.sharma@example.com"))
        with pytest.raises(IntegrityError, match="uq_customers_tenant_email"):
            await s.flush()


async def test_user_email_unique_across_all_tenants(two_tenants: TwoTenants) -> None:
    # Login finds the user by email before knowing the tenant, so emails can't repeat.
    async with two_tenants.session_for(two_tenants.b) as s:
        s.add(User(email="agent@shop-a.example.com", name="Copy", role=UserRole.VIEWER))
        with pytest.raises(IntegrityError, match="uq_users_email"):
            await s.flush()


async def test_staff_message_needs_an_author(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        s.add(
            Message(
                conversation_id=two_tenants.a.conversation.id,
                sender=MessageSender.STAFF,
                content="Hi, I'm taking over.",
            )
        )
        with pytest.raises(IntegrityError, match="ck_messages_staff_has_author"):
            await s.flush()


async def test_staff_message_with_author_is_fine(two_tenants: TwoTenants) -> None:
    async with two_tenants.session_for(two_tenants.a) as s:
        s.add(
            Message(
                conversation_id=two_tenants.a.conversation.id,
                sender=MessageSender.STAFF,
                author_user_id=two_tenants.a.user.id,
                content="Hi, I'm taking over.",
            )
        )
        await s.flush()


async def test_status_outside_the_allowed_list_is_rejected(two_tenants: TwoTenants) -> None:
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        with pytest.raises(IntegrityError, match="ck_conversations_conversationstatus"):
            await s.execute(
                text("UPDATE conversations SET status = 'escalated' WHERE id = :id"),
                {"id": two_tenants.a.conversation.id},
            )


async def test_tenant_must_exist(two_tenants: TwoTenants) -> None:
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        s.add(Customer(tenant_id=uuid.uuid4(), email="x@example.com"))  # no such tenant
        with pytest.raises(IntegrityError, match="fk_customers_tenant_id_tenants"):
            await s.flush()


async def test_tool_call_records_the_outcome(two_tenants: TwoTenants) -> None:
    a = two_tenants.a
    async with two_tenants.session_for(a) as s:
        run = AgentRun(conversation_id=a.conversation.id, status=AgentRunStatus.RUNNING)
        call = ToolCall(
            agent_run=run,
            agent_name="tracking_worker",
            tool_name="get_shipments",
            arguments={"order_number": "ORD-10002"},
            status=ToolCallStatus.EXECUTED,
            policy_decision=PolicyDecision.ALLOW,
            result={"status": "in_transit", "estimated_delivery": "2026-01-16"},
            started_at=datetime(2026, 1, 15, 12, 0, tzinfo=UTC),
            finished_at=datetime(2026, 1, 15, 12, 0, 1, tzinfo=UTC),
        )
        s.add_all([run, call])
        await s.commit()
    assert call.finished_at and call.started_at
    assert (call.finished_at - call.started_at).total_seconds() == 1


async def test_messages_in_one_transaction_keep_their_order(two_tenants: TwoTenants) -> None:
    # An agent run may write several messages in one transaction. Each must get its own
    # timestamp (clock_timestamp, not now()), or their order would be left to chance.
    a = two_tenants.a
    async with two_tenants.session_for(a) as s:
        for i in range(3):
            s.add(
                Message(conversation_id=a.conversation.id, sender=MessageSender.AI, content=f"{i}")
            )
            await s.flush()
        await s.commit()
    async with two_tenants.session_for(a) as s:
        conversation = await s.scalar(
            select(Conversation)
            .where(Conversation.id == a.conversation.id)
            .options(selectinload(Conversation.messages))
        )
    assert conversation is not None
    newest = conversation.messages[-3:]
    assert [m.content for m in newest] == ["0", "1", "2"]
    assert len({m.created_at for m in newest}) == 3  # three distinct times

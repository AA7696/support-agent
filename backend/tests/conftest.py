"""Shared fixtures, following store_api's pattern (D-024).

- A real Postgres database, `support_agent_test`, next to the dev `support_agent` database.
- The schema is built by the Alembic migrations (`upgrade head`), exactly as in dev and
  production, so the tests also prove the migrations work. It includes the seeded
  version 1 tenant.
- Each test runs inside an outer transaction that is rolled back afterwards; commits made
  by the code under test become savepoints inside it.
- Async tests run on the Selector event loop: psycopg's async mode can't use Windows'
  default Proactor loop.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from support_agent.config import settings
from support_agent.db.models import (
    Conversation,
    Customer,
    Message,
    MessageSender,
    Tenant,
    User,
    UserRole,
)
from support_agent.db.session import all_tenants_session, tenant_session


@pytest.fixture(scope="session")
def anyio_backend() -> tuple[str, dict[str, Any]]:
    return "asyncio", {"loop_factory": asyncio.SelectorEventLoop}


BACKEND_DIR = Path(__file__).resolve().parents[1]


def database_url_for_tests(suffix: str = "_test") -> str:
    """The dev database's URL with a suffix: support_agent -> support_agent_test."""
    url = make_url(settings.database_url)
    return url.set(database=f"{url.database}{suffix}").render_as_string(hide_password=False)


def alembic_config(url: str) -> Config:
    """backend/alembic.ini, pointed at `url` instead of DATABASE_URL (see migrations/env.py)."""
    cfg = Config(BACKEND_DIR / "alembic.ini")
    cfg.attributes["database_url"] = url
    return cfg


def ensure_database(url: str) -> None:
    """Create the test database if it doesn't exist (CREATE DATABASE needs autocommit)."""
    u = make_url(url)
    with psycopg.connect(
        host=u.host, port=u.port, user=u.username, password=u.password, dbname="postgres",
        autocommit=True,
    ) as conn:  # fmt: skip
        if not conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (u.database,)
        ).fetchone():
            conn.execute(f'CREATE DATABASE "{u.database}"')


def wipe_database(url: str) -> None:
    """Empty the database completely: tables, alembic_version and the vector extension.

    Dropping the whole schema (not `downgrade base`) also clears a database left half-built
    by a crashed run, or one whose tables were made some other way.
    """
    u = make_url(url)
    assert (u.database or "").endswith("_test"), url  # never wipe a real database
    ensure_database(url)
    with psycopg.connect(
        host=u.host, port=u.port, user=u.username, password=u.password, dbname=u.database,
        autocommit=True,
    ) as conn:  # fmt: skip
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")


@pytest.fixture(scope="session")
async def engine() -> AsyncIterator[AsyncEngine]:
    url = database_url_for_tests()
    try:
        wipe_database(url)
    except psycopg.OperationalError as exc:
        pytest.exit(f"Postgres not reachable; run `docker compose up -d` first.\n{exc}")
    # The real migrations, the same way `alembic upgrade head` runs them in dev. Sync is
    # fine here: it finishes before any test starts.
    command.upgrade(alembic_config(url), "head")
    test_engine = create_async_engine(url)
    yield test_engine
    await test_engine.dispose()


@pytest.fixture
async def connection(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """One connection per test, inside a transaction that is always rolled back."""
    async with engine.connect() as conn:
        outer = await conn.begin()
        try:
            yield conn
        finally:
            await outer.rollback()


@pytest.fixture
def sessions(connection: AsyncConnection) -> async_sessionmaker[AsyncSession]:
    """A session factory bound to the test's connection; commits become savepoints."""
    return async_sessionmaker(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )


# --- Two tenants with a little data each -----------------------------------------


@dataclass
class TenantData:
    tenant: Tenant
    user: User
    customer: Customer
    conversation: Conversation


@dataclass
class TwoTenants:
    a: TenantData
    b: TenantData
    sessions: async_sessionmaker[AsyncSession]

    def session_for(self, data: TenantData) -> AsyncSession:
        return tenant_session(data.tenant.id, factory=self.sessions)


async def make_tenant(session: AsyncSession, slug: str) -> TenantData:
    tenant = Tenant(
        slug=slug,
        name=slug.title(),
        store_api_url=f"http://{slug}.store.internal",
        store_api_token_ref="STORE_API_TOKEN",
    )
    session.add(tenant)
    await session.flush()  # get tenant.id for the rows below
    user = User(
        tenant_id=tenant.id, email=f"agent@{slug}.example.com", name="Agent", role=UserRole.AGENT
    )
    # Both tenants have a customer with the same email: allowed, they're different stores.
    customer = Customer(tenant_id=tenant.id, email="riya.sharma@example.com", name="Riya")
    conversation = Conversation(tenant_id=tenant.id, customer=customer, subject=f"{slug} order")
    message = Message(
        tenant_id=tenant.id,
        conversation=conversation,
        sender=MessageSender.CUSTOMER,
        content=f"Where is my {slug} order?",
    )
    session.add_all([user, customer, conversation, message])
    await session.flush()
    return TenantData(tenant, user, customer, conversation)


@pytest.fixture
async def two_tenants(sessions: async_sessionmaker[AsyncSession]) -> TwoTenants:
    async with all_tenants_session(factory=sessions) as s:
        a = await make_tenant(s, "shop-a")
        b = await make_tenant(s, "shop-b")
        await s.commit()
    return TwoTenants(a, b, sessions)


@pytest.fixture
def new_id() -> Callable[[], uuid.UUID]:
    return uuid.uuid4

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
from datetime import timedelta
from functools import cache
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from openai import AsyncOpenAI
from pydantic import SecretStr
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from support_agent.agents.store_client import (
    DEFAULT_STORE_TOKEN_REF,
    OrderNotFound,
    SecretNotFound,
    StoreClient,
    StoreUnavailable,
    resolve_secret,
)
from support_agent.agents.store_tools import make_tools
from support_agent.agents.tools import Tool
from support_agent.api.app import create_app
from support_agent.api.deps import get_session_factory
from support_agent.auth.customer_tokens import create_customer_token
from support_agent.auth.passwords import hash_password
from support_agent.checkpoints import open_checkpointer
from support_agent.config import settings
from support_agent.db.models import (
    DEFAULT_CUSTOMER_SECRET_REF,
    Conversation,
    Customer,
    Message,
    MessageSender,
    Tenant,
    User,
    UserRole,
)
from support_agent.db.session import all_tenants_session, tenant_session
from support_agent.events import READ_TIMEOUT, RedisEvents
from support_agent.policy import DEFAULT_RULES, StorePolicy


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


# --- Logins (Step 2.3) -------------------------------------------------------------

TEST_JWT_SECRET = "test-only-jwt-secret-at-least-32-characters-long"
TEST_CUSTOMER_SECRET = "test-only-customer-token-secret-at-least-32-chars"


def customer_headers(
    email: str, slug: str = "shop-a", name: str | None = None, secret: str = TEST_CUSTOMER_SECRET
) -> dict[str, str]:
    """The Authorization header of a customer the shop's site vouches for (Step 6.3)."""
    token = create_customer_token(
        email=email, tenant_slug=slug, secret=secret, expires_in=timedelta(minutes=30), name=name
    )
    return {"Authorization": f"Bearer {token}"}


PASSWORD = "correct horse battery staple"


@cache
def password_hash() -> str:
    """Hashed once per run: Argon2 is slow on purpose, and every staff user shares it."""
    return hash_password(PASSWORD)


@dataclass
class Staff:
    """Shop-a has one user per role; shop-b has an agent. Everyone's password is PASSWORD."""

    tenants: TwoTenants
    admin_a: User
    agent_a: User
    viewer_a: User
    agent_b: User


@pytest.fixture
async def staff(two_tenants: TwoTenants) -> Staff:
    a, b = two_tenants.a, two_tenants.b
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        agent_a = await s.get_one(User, a.user.id)
        agent_b = await s.get_one(User, b.user.id)
        agent_a.password_hash = agent_b.password_hash = password_hash()
        admin_a, viewer_a = (
            User(
                tenant_id=a.tenant.id,
                email=f"{role.value}@shop-a.example.com",
                name=role.value.title(),
                role=role,
                password_hash=password_hash(),
            )
            for role in (UserRole.ADMIN, UserRole.VIEWER)
        )
        s.add_all([admin_a, viewer_a])
        await s.commit()
    return Staff(two_tenants, admin_a, agent_a, viewer_a, agent_b)


@pytest.fixture
def app(sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """The real app, on the rolled-back test sessions, with a known JWT secret. Tests that
    need more (the checkpointer, the queue) add their own dependency overrides."""
    monkeypatch.setattr(settings, "jwt_secret", SecretStr(TEST_JWT_SECRET))
    # Every test tenant's customer-token secret reference (the default) resolves to this.
    monkeypatch.setenv(DEFAULT_CUSTOMER_SECRET_REF, TEST_CUSTOMER_SECRET)
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: sessions
    return app


@pytest.fixture
async def api(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """A client for the app. ASGITransport doesn't run the app's lifespan."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture
async def checkpointer(engine: AsyncEngine) -> AsyncIterator[AsyncPostgresSaver]:
    """The real Postgres checkpointer on the test database (Step 5.2). It uses its own
    connections, so what it writes is not rolled back; every test's thread ids are new,
    and the database is wiped at the start of each test session."""
    async with open_checkpointer(database_url_for_tests(), max_size=2) as saver:
        yield saver


def redis_url_for_tests() -> str:
    """The dev Redis, database 15 instead of 0: test streams never sit beside real ones."""
    base = settings.redis_url.rsplit("/", 1)[0]
    return f"{base}/15"


@pytest.fixture
async def redis_events() -> AsyncIterator[RedisEvents]:
    """The real Redis streams (Step 5.3), on database 15. Every test's tenant and
    conversation ids are new, so the stream keys never collide; they expire on their own."""
    events = RedisEvents.from_settings(redis_url_for_tests(), socket_timeout=READ_TIMEOUT)
    if not await events.is_reachable():
        await events.aclose()
        pytest.exit("Redis not reachable; run `docker compose up -d` first.")
    yield events
    await events.aclose()


async def login(client: AsyncClient, user: User) -> dict[str, str]:
    """Log in as `user` and return the Authorization header to send."""
    r = await client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


# --- The real store-api and model (opt-in: `-m store`, `-m live`) --------------------------


@pytest.fixture
async def live_store() -> AsyncIterator[StoreClient]:
    """A client for the running store-api (`uv run store-reset` then `uv run store-api` in
    store_api/). Skips the test if there is no token or the store isn't answering."""
    try:
        token = resolve_secret(DEFAULT_STORE_TOKEN_REF)
    except SecretNotFound:
        pytest.skip("STORE_API_TOKEN not set")
    async with StoreClient(settings.store_api_url, token) as store:
        try:
            await store.get_order("ORD-10001")
        except (StoreUnavailable, OrderNotFound):
            pytest.skip(f"store-api not answering at {settings.store_api_url} (or not seeded)")
        yield store


@pytest.fixture
def live_tools(live_store: StoreClient) -> dict[str, Tool]:
    """The real tools over the running store-api, for tests that also call the model."""
    if settings.openai_api_key is None:
        pytest.skip("OPENAI_API_KEY not set")
    return make_tools(live_store)


@pytest.fixture
def live_policy(live_store: StoreClient) -> StorePolicy:
    """The policy engine with the default rules, its facts from the running store-api."""
    return StorePolicy(DEFAULT_RULES, live_store)


@pytest.fixture
async def openai_client() -> AsyncIterator[AsyncOpenAI]:
    """A real OpenAI client, closed after the test. An unclosed one is cleaned up later by
    the garbage collector, after its event loop has gone, and fails whatever test is
    running then with "Event loop is closed". Skips the test without OPENAI_API_KEY."""
    if settings.openai_api_key is None:
        pytest.skip("OPENAI_API_KEY not set")
    async with AsyncOpenAI(api_key=settings.openai_api_key.get_secret_value(), timeout=60) as c:
        yield c

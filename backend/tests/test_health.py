"""Health checks and the worker's startup check."""

import pytest
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from support_agent.api.app import create_app
from support_agent.api.deps import get_engine
from support_agent.db.health import database_is_reachable

pytestmark = pytest.mark.anyio


def client_with(engine: AsyncEngine) -> AsyncClient:
    app = create_app()
    app.dependency_overrides[get_engine] = lambda: engine
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# Nothing listens on port 1, so connecting fails straight away.
UNREACHABLE = "postgresql+psycopg://support:support@127.0.0.1:1/nowhere"


async def test_live_needs_nothing() -> None:
    dead = create_async_engine(UNREACHABLE)
    async with client_with(dead) as client:
        r = await client.get("/health/live")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_ready_when_database_is_up(engine: AsyncEngine) -> None:
    async with client_with(engine) as client:
        r = await client.get("/health/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok"}


async def test_not_ready_when_database_is_down() -> None:
    dead = create_async_engine(UNREACHABLE)
    async with client_with(dead) as client:
        r = await client.get("/health/ready")
    assert r.status_code == 503
    assert r.json() == {"status": "unavailable", "database": "unreachable"}
    await dead.dispose()


async def test_reachability_check_never_raises() -> None:
    dead = create_async_engine(UNREACHABLE)
    assert await database_is_reachable(dead, timeout_seconds=1) is False
    await dead.dispose()

"""FastAPI dependencies. Routes ask for these instead of importing globals, so tests can
swap them with app.dependency_overrides (the pattern from store_api)."""

from sqlalchemy.ext.asyncio import AsyncEngine

from support_agent.db.session import engine


def get_engine() -> AsyncEngine:
    return engine

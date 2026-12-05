"""Database reachability check, shared by the api's readiness check and the worker."""

import asyncio

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine


async def database_is_reachable(engine: AsyncEngine, timeout_seconds: float = 2.0) -> bool:
    """True if `SELECT 1` succeeds within the timeout. Never raises."""
    try:
        async with asyncio.timeout(timeout_seconds):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        return True
    except (SQLAlchemyError, OSError, TimeoutError):
        # Connection refused, bad credentials, database missing, or too slow.
        return False

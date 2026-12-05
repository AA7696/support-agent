"""Async database engine and sessions.

Always open sessions through `tenant_session()` (normal work) or `all_tenants_session()`
(the rare code that must see every tenant), so the tenant filter knows what to do.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from support_agent.config import settings
from support_agent.db import tenancy  # registers the tenant filter events

# One engine per process: a pool of reusable connections (same idea as store_api).
engine = create_async_engine(settings.database_url, pool_pre_ping=True, echo=settings.sql_echo)

# expire_on_commit=False: objects stay readable after commit. Async sessions can't reload
# expired attributes implicitly (that would be hidden I/O), so this matters even more here.
SessionFactory = async_sessionmaker(engine, expire_on_commit=False)


def tenant_session(
    tenant_id: uuid.UUID, factory: async_sessionmaker[AsyncSession] = SessionFactory
) -> AsyncSession:
    """A session that can only see and write `tenant_id`'s rows."""
    session = factory()
    tenancy.scope_session(session.sync_session, tenant_id, all_tenants=False)
    return session


def all_tenants_session(
    factory: async_sessionmaker[AsyncSession] = SessionFactory,
) -> AsyncSession:
    """A session that sees every tenant. Only for login lookups and admin scripts."""
    session = factory()
    tenancy.scope_session(session.sync_session, None, all_tenants=True)
    return session

"""Database connection: one engine for the process, sessions made from it."""

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from store_api.config import settings

# The engine owns a pool of connections and is created once per process.
# pool_pre_ping checks a connection still works before handing it out,
# so a Postgres restart doesn't cause one failed request.
engine = create_engine(settings.store_database_url, pool_pre_ping=True)

# A session is one unit of work: queries plus the changes to commit together.
# expire_on_commit=False keeps objects readable after commit.
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request, closed when the request ends.

    Routes that change data call session.commit() themselves; anything not
    committed is rolled back when the session closes.
    """
    with SessionLocal() as session:
        yield session

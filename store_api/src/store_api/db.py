"""Database connection: one engine for the process, sessions made from it."""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from store_api.config import settings

# The engine owns a pool of connections and is created once per process.
# pool_pre_ping checks a connection still works before handing it out,
# so a Postgres restart doesn't cause one failed request.
engine = create_engine(settings.store_database_url, pool_pre_ping=True)

# A session is one unit of work: queries plus the changes to commit together.
# expire_on_commit=False keeps objects readable after commit.
SessionLocal = sessionmaker(engine, expire_on_commit=False)

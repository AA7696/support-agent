"""Runs on every Alembic command: connects to the database and runs the migrations.

Sync, not async (D-026): a migration is a one-off sequential script, so async gains nothing,
and a sync connection avoids the Windows event-loop issue psycopg's async mode has. The
same postgresql+psycopg URL works for both, so the app stays async.
"""

from logging.config import fileConfig
from typing import Any

from alembic import context
from sqlalchemy import create_engine, pool

from support_agent.checkpoints import CHECKPOINT_TABLES
from support_agent.config import settings
from support_agent.db import models  # noqa: F401  (registers every table on Base.metadata)
from support_agent.db.base import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# What autogenerate compares the database against: the models.
target_metadata = Base.metadata


def database_url() -> str:
    """The app's DATABASE_URL, unless the caller passed another (the tests pass the
    `_test` database's URL this way)."""
    url = config.attributes.get("database_url") or settings.database_url
    return str(url)


def include_object(
    obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    """Leave LangGraph's checkpoint tables alone (Step 5.2): the checkpointer library owns
    them and they aren't in our models, so autogenerate would otherwise drop them."""
    table = name if type_ == "table" else getattr(getattr(obj, "table", None), "name", None)
    return table not in CHECKPOINT_TABLES


def configure(**kwargs: Any) -> None:
    context.configure(
        target_metadata=target_metadata,
        include_object=include_object,
        # Also notice changed column types and server defaults, not only new/removed columns.
        compare_type=True,
        compare_server_default=True,
        **kwargs,
    )


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it (e.g. for a DBA
    to review before a deploy)."""
    configure(url=database_url(), literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # NullPool: open one connection, close it when done. Nothing to reuse in a one-off run.
    engine = create_engine(database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        configure(connection=connection)
        # Postgres can roll back DDL, so a failing upgrade leaves the database unchanged.
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

"""Saving each agent run's state to Postgres as it goes (Step 5.2).

LangGraph's checkpointer writes a snapshot of the graph's state after every step. A run
that stops part-way (the worker died, a model call failed) continues from the last
snapshot instead of starting over; the same mechanism will pause a run for a person's
approval in Step 6.2.

- **Threads.** Checkpoints are grouped by thread id. One thread per agent run, named by
  `thread_id_for()` from the run's own tenant and id. The checkpoint tables have no
  tenant_id column, so the tenant filter of db/tenancy.py can't reach them: building every
  thread id here, from a run already loaded through a tenant session, is what keeps one
  tenant's saved state out of another's.
- **Tables.** Owned by the library, created by an Alembic revision (see
  migrations/versions/*_checkpoint_tables_and_run_resumes.py).
- **Serializing.** The state holds our own dataclasses and Pydantic forms. Loading a
  checkpoint rebuilds them by importing the class it names, so only the classes listed in
  STATE_TYPES may be rebuilt. Any other class comes back as a plain dict (with a warning),
  which tests/test_checkpoints.py makes sure never happens to a real run's state.
- **Connections.** The checkpointer uses psycopg directly, not SQLAlchemy: its own small
  pool, with the settings the library requires (autocommit, dict rows, no prepared
  statements).
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.postgres.base import BasePostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import make_url

from support_agent.agents.calls import CallInfo
from support_agent.agents.departments import Report
from support_agent.agents.hand_loop import (
    AgentResult,
    DepartmentResult,
    ModelTurn,
    Step,
    ToolRequest,
    ToolRun,
)
from support_agent.agents.manager import (
    BillingDecision,
    ManagerDecision,
    ManagerTurn,
    OrdersDecision,
)
from support_agent.agents.supervisor import Problem, Review, SupervisorTurn, Verdict
from support_agent.agents.triage import Plan, Request, Triage, TriageTurn
from support_agent.config import settings

CHECKPOINT_TABLES = frozenset(
    {"checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"}
)

# Every class that can appear in a graph's state: the triage graph's, each department's
# and each worker agent's. A new class in the state must be added here.
STATE_TYPES: tuple[type, ...] = (
    # calls.py (Step 7.2)
    CallInfo,
    # triage.py
    TriageTurn,
    Triage,
    Request,
    Plan,
    # hand_loop.py
    AgentResult,
    DepartmentResult,
    Step,
    ToolRun,
    ModelTurn,
    ToolRequest,
    # manager.py and departments.py
    ManagerTurn,
    ManagerDecision,
    OrdersDecision,
    BillingDecision,
    Report,
    # supervisor.py
    Review,
    SupervisorTurn,
    Verdict,
    Problem,
)


def thread_id_for(tenant_id: uuid.UUID, agent_run_id: uuid.UUID) -> str:
    """The one place thread ids are made: the tenant first, so no two tenants share one."""
    return f"tenant:{tenant_id}:run:{agent_run_id}"


def serializer() -> JsonPlusSerializer:
    """Rebuilds only our state classes (plus the library's own safe types)."""
    return JsonPlusSerializer(allowed_msgpack_modules=STATE_TYPES)


def conninfo(database_url: str) -> str:
    """psycopg's connection string from our SQLAlchemy URL (drops the "+psycopg")."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


@asynccontextmanager
async def open_checkpointer(
    database_url: str | None = None, *, max_size: int = 4
) -> AsyncIterator[AsyncPostgresSaver]:
    """A checkpointer on its own connection pool, closed on exit."""
    pool: AsyncConnectionPool[AsyncConnection[DictRow]] = AsyncConnectionPool(
        conninfo(database_url or settings.database_url),
        min_size=1,
        max_size=max_size,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    await pool.open()
    try:
        yield AsyncPostgresSaver(pool, serde=serializer())
    finally:
        await pool.close()


async def missing_migrations(saver: AsyncPostgresSaver) -> int:
    """How many of the library's own migrations the database lacks (0: ready). Checked at
    startup: a library upgrade can need a new Alembic revision."""
    async with saver._cursor() as cur:  # the library's own connection handling
        await cur.execute("SELECT max(v) AS v FROM checkpoint_migrations")
        row = await cur.fetchone()
    applied = (row["v"] + 1) if row and row["v"] is not None else 0
    return len(BasePostgresSaver.MIGRATIONS) - applied

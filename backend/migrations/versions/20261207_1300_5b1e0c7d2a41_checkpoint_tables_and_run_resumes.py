"""checkpoint tables and run resumes

Revision ID: 5b1e0c7d2a41
Revises: 77c528c22a92
Create Date: 2026-12-07 13:00:00+00:00

Step 5.2: LangGraph's Postgres checkpointer saves each agent run's state after every step.

Its four tables (checkpoint_migrations, checkpoints, checkpoint_blobs, checkpoint_writes)
belong to the library: it ships their SQL as a numbered list and records the versions it
has applied in checkpoint_migrations. Instead of calling its setup() at runtime, this
revision applies that SQL, so `alembic upgrade head` still builds the whole schema (and
`--sql` can print it). migrations/env.py keeps autogenerate from trying to drop the
tables, which are not in our models.

It applies exactly the first CHECKPOINT_MIGRATIONS of the library's list (all of them in
langgraph-checkpoint-postgres 3.2.1), so it does the same thing after a library upgrade.
If an upgrade adds migrations, add a revision that applies the new ones; the worker
refuses to start until the database has every migration its library expects.

Some of the library's SQL is CREATE INDEX CONCURRENTLY, which Postgres refuses inside a
transaction, hence the autocommit block.

Also: agent_runs.resumes, how many times a run continued from a checkpoint.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from langgraph.checkpoint.postgres.base import BasePostgresSaver

# revision identifiers, used by Alembic.
revision: str = "5b1e0c7d2a41"
down_revision: str | Sequence[str] | None = "77c528c22a92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECKPOINT_MIGRATIONS = 10


def upgrade() -> None:
    op.add_column(
        "agent_runs",
        sa.Column("resumes", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    with op.get_context().autocommit_block():
        for version, statement in enumerate(BasePostgresSaver.MIGRATIONS[:CHECKPOINT_MIGRATIONS]):
            op.execute(statement)
            # As the library's setup() does: record each version applied.
            op.execute(
                sa.text(
                    "INSERT INTO checkpoint_migrations (v) VALUES (:v) ON CONFLICT DO NOTHING"
                ).bindparams(v=version)
            )


def downgrade() -> None:
    for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints", "checkpoint_migrations"):
        op.drop_table(table)
    op.drop_column("agent_runs", "resumes")

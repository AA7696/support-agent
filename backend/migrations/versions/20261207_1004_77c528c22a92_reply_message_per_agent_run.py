"""reply message per agent run

Revision ID: 77c528c22a92
Revises: 000c22022a5f
Create Date: 2026-12-07 10:04:23.657038+00:00

Step 5.1: an AI reply records the agent run that wrote it, and a unique constraint lets a
run post at most one reply. SQS can deliver a job twice; if two workers ever finish the
same run, the database refuses the second reply.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "77c528c22a92"
down_revision: str | Sequence[str] | None = "000c22022a5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("agent_run_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint(op.f("uq_messages_agent_run_id"), "messages", ["agent_run_id"])
    op.create_foreign_key(
        op.f("fk_messages_agent_run_id_agent_runs"),
        "messages",
        "agent_runs",
        ["agent_run_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(op.f("fk_messages_agent_run_id_agent_runs"), "messages", type_="foreignkey")
    op.drop_constraint(op.f("uq_messages_agent_run_id"), "messages", type_="unique")
    op.drop_column("messages", "agent_run_id")

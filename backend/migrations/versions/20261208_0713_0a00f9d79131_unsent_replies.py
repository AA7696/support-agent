"""unsent replies

Revision ID: 0a00f9d79131
Revises: 34d466b0c79a
Create Date: 2026-12-08 07:13:59.378920+00:00

Step 7.3: a run that finishes after a staff member took over keeps its answer here instead
of posting it (D-043). One nullable column: existing runs need nothing.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0a00f9d79131"
down_revision: str | Sequence[str] | None = "34d466b0c79a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_runs", sa.Column("unsent_reply", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_runs", "unsent_reply")

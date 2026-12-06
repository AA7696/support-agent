"""enable pgvector

Revision ID: 7c069f30fbaa
Revises:
Create Date: 2026-12-06 07:51:22.873574+00:00

The first migration, so every later one (Step 4.1's knowledge-base embeddings) can rely
on the `vector` type existing. Extensions belong to the database, not to a table, so this
gets its own revision instead of hiding inside the schema one.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c069f30fbaa"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # IF NOT EXISTS: harmless on a database where someone already enabled it by hand.
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")


def downgrade() -> None:
    op.execute("DROP EXTENSION IF EXISTS vector")

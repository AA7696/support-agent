"""customer tokens and message flags

Revision ID: 155907d0805a
Revises: 08a7ae760b35
Create Date: 2026-12-07 19:44:37.365970+00:00

Step 6.3: customers prove who they are with a token signed by the store's site. Each
tenant names the secret that signs its customers' tokens (a reference, like the store
token; existing tenants get CUSTOMER_TOKEN_SECRET). Customer messages can be flagged as
suspicious, with the reason and the time.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "155907d0805a"
down_revision: str | Sequence[str] | None = "08a7ae760b35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("flag_reason", sa.Text(), nullable=True))
    op.add_column("messages", sa.Column("flagged_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "tenants",
        sa.Column(
            "customer_token_secret_ref",
            sa.String(length=200),
            server_default="CUSTOMER_TOKEN_SECRET",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("tenants", "customer_token_secret_ref")
    op.drop_column("messages", "flagged_at")
    op.drop_column("messages", "flag_reason")

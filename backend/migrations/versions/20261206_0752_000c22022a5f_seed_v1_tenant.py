"""seed v1 tenant

Revision ID: 000c22022a5f
Revises: ce5c80f6f9d1
Create Date: 2026-12-06 07:52:00+00:00

Version 1 serves one store, but every table already carries tenant_id (D-018), so that
one store needs its tenant row before anything else can be written.

A data migration: it describes the table inline with sa.table() instead of importing the
Tenant model. Models change over time; this file must keep doing exactly what it did on
the day it was written.
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from support_agent.config import settings

# revision identifiers, used by Alembic.
revision: str = "000c22022a5f"
down_revision: str | Sequence[str] | None = "ce5c80f6f9d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Fixed, so every environment (dev, test, production) has the same id for this tenant.
DEFAULT_TENANT_ID = uuid.UUID("d90c35a4-fae9-4cbb-9aaf-8344b55319f1")

tenants = sa.table(
    "tenants",
    sa.column("id", sa.Uuid()),
    sa.column("slug", sa.String()),
    sa.column("name", sa.String()),
    sa.column("store_api_url", sa.String()),
    sa.column("store_api_token_ref", sa.String()),
)


def upgrade() -> None:
    op.bulk_insert(
        tenants,
        [
            {
                "id": DEFAULT_TENANT_ID,
                "slug": "demo-store",
                "name": "Demo Store",
                # Read from STORE_API_URL when the migration runs: each environment has
                # its own store address.
                "store_api_url": settings.store_api_url,
                # The name of the environment variable holding the token, never the
                # token itself (D-021). Step 3.3 resolves it.
                "store_api_token_ref": "STORE_API_TOKEN",
            }
        ],
    )


def downgrade() -> None:
    # Fails with a foreign-key error if the tenant still has customers, users, etc.:
    # better than silently deleting real data.
    op.execute(tenants.delete().where(tenants.c.id == DEFAULT_TENANT_ID))

"""policies

Revision ID: 9d3f6a1b8c27
Revises: 5b1e0c7d2a41
Create Date: 2026-12-07 16:00:00+00:00

Step 6.1: the policy engine's rules live in data, one `policies` row per tenant, and each
tool call records which rule decided it and from which version of the rules.

Also seeds demo-store's rules. A data migration: the values are written out here, not
imported from policy.DEFAULT_RULES, so this file keeps doing what it did on the day it
was written even after the defaults change.
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "9d3f6a1b8c27"
down_revision: str | Sequence[str] | None = "5b1e0c7d2a41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEMO_STORE_ID = "d90c35a4-fae9-4cbb-9aaf-8344b55319f1"  # from seed_v1_tenant
DEMO_STORE_POLICY_ID = "5f0a7e0e-8f3c-4a39-9a6e-3c1f2b7d9e41"

DEMO_STORE_RULES = {
    "tools_by_agent": {
        "assistant": ["lookup_order", "track_shipment", "get_payments", "search_policy"],
        "orders.tracking": ["lookup_order", "track_shipment"],
        "orders.order_help": ["lookup_order", "search_policy"],
        "orders.cancellations": ["lookup_order", "cancel_order"],
        "billing.payments": ["lookup_order", "get_payments"],
        "billing.refunds": ["track_shipment", "search_policy"],
        "billing.refund_desk": ["get_payments", "issue_refund"],
    },
    "always_approve": [],
    "refund_auto_limit_paise": 200000,
    "refund_window_days": 30,
}


def upgrade() -> None:
    op.create_table(
        "policies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("rules", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_policies_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_policies")),
        sa.UniqueConstraint("tenant_id", name=op.f("uq_policies_tenant_id")),
    )
    op.create_index(op.f("ix_policies_tenant_id"), "policies", ["tenant_id"], unique=False)
    op.add_column("tool_calls", sa.Column("policy_rule", sa.String(length=60), nullable=True))
    op.add_column("tool_calls", sa.Column("policy_version", sa.Integer(), nullable=True))
    # The rules go in as JSON text cast to jsonb, so `alembic upgrade head --sql` can
    # print this insert too (SQLAlchemy can't write a JSONB value as a literal).
    op.execute(
        sa.text(
            "INSERT INTO policies (id, tenant_id, version, rules) "
            "VALUES (CAST(:id AS uuid), CAST(:tenant_id AS uuid), 1, CAST(:rules AS jsonb))"
        ).bindparams(
            sa.bindparam("id", DEMO_STORE_POLICY_ID, type_=sa.String()),
            sa.bindparam("tenant_id", DEMO_STORE_ID, type_=sa.String()),
            sa.bindparam("rules", json.dumps(DEMO_STORE_RULES), type_=sa.String()),
        )
    )


def downgrade() -> None:
    op.drop_column("tool_calls", "policy_version")
    op.drop_column("tool_calls", "policy_rule")
    op.drop_index(op.f("ix_policies_tenant_id"), table_name="policies")
    op.drop_table("policies")

"""trace spans

Revision ID: 34d466b0c79a
Revises: 155907d0805a
Create Date: 2026-12-07 21:04:09.137057+00:00

Step 7.2: the trace view's data (D-042). Each agent run's work as a tree of spans (the
run, its departments and workers, every model call and tool call), with times, tokens and
cost, written by the worker when it saves the run. A new table only: existing runs simply
have no spans and show their totals.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "34d466b0c79a"
down_revision: str | Sequence[str] | None = "155907d0805a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "trace_spans",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("agent_run_id", sa.Uuid(), nullable=False),
        sa.Column("parent_id", sa.Uuid(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("agent", sa.String(length=80), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seconds", sa.Double(), nullable=False),
        sa.Column("model", sa.String(length=80), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("cached_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_micro_usd", sa.Integer(), nullable=False),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["agent_run_id"], ["agent_runs.id"], name=op.f("fk_trace_spans_agent_run_id_agent_runs")
        ),
        sa.ForeignKeyConstraint(
            ["parent_id"], ["trace_spans.id"], name=op.f("fk_trace_spans_parent_id_trace_spans")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_trace_spans_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trace_spans")),
    )
    op.create_index(
        op.f("ix_trace_spans_agent_run_id"), "trace_spans", ["agent_run_id"], unique=False
    )
    op.create_index(op.f("ix_trace_spans_tenant_id"), "trace_spans", ["tenant_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_trace_spans_tenant_id"), table_name="trace_spans")
    op.drop_index(op.f("ix_trace_spans_agent_run_id"), table_name="trace_spans")
    op.drop_table("trace_spans")

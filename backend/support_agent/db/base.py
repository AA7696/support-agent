"""Base class and mixins shared by every table."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, Enum, ForeignKey, MetaData, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Predictable constraint names, e.g. "fk_messages_conversation_id_conversations".
# Alembic (Step 2.2) relies on these to write changes that can be reversed.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    # Python type -> database type, so models can just write Mapped[datetime] etc.
    type_annotation_map = {  # noqa: RUF012
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
    }


def status_column(enum_cls: type[StrEnum]) -> Enum:
    """Text column limited to the enum's values by a CHECK constraint (as in store_api)."""
    return Enum(
        enum_cls,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda cls: [member.value for member in cls],
    )


class UUIDPrimaryKey:
    """Random UUID ids: safe to put in URLs, SSE channels and queue messages (not guessable),
    and the app can create the id before the row is inserted."""

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4, sort_order=-20)


class CreatedAt:
    # clock_timestamp(), not now(): now() is the time the *transaction* started, so every
    # row written in one transaction (e.g. several messages from one agent run) would get
    # the same time and their order would be lost.
    created_at: Mapped[datetime] = mapped_column(
        server_default=func.clock_timestamp(), sort_order=100
    )


class TenantScoped:
    """Marks a table as belonging to one tenant (D-018).

    Every query on these tables is filtered to the session's tenant automatically, and new
    rows get the session's tenant stamped on them (see db/tenancy.py).
    """

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id"), index=True, sort_order=-10
    )

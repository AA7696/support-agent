"""The tenant filter: the one place that keeps each tenant's data separate (D-018).

Every session carries the tenant it works for in `session.info`. Two SQLAlchemy events
then apply it to everything the session does, so no query can forget it:

- Reads, updates and deletes (`do_orm_execute`): `WHERE tenant_id = <tenant>` is added for
  every TenantScoped table in the statement, including joins and relationship loads.
- Writes (`before_flush`): new rows get the session's tenant stamped on them; a row for
  another tenant, or moving a row to another tenant, is refused.

It fails closed: a session with no tenant set can't touch tenant tables at all. Code that
genuinely needs every tenant (login looks a user up by email before the tenant is known,
admin scripts) must ask for it by name with `all_tenants=True`.

Raw SQL (`text(...)`) bypasses the ORM and so this filter: never use it on tenant tables.
"""

import uuid

from sqlalchemy import event
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from support_agent.db.base import TenantScoped

TENANT_ID = "tenant_id"
ALL_TENANTS = "all_tenants"


class TenantError(RuntimeError):
    """A tenant rule was broken. Always a bug in our code, never a user error."""


def scope_session(session: Session, tenant_id: uuid.UUID | None, *, all_tenants: bool) -> None:
    """Record which tenant a session works for. Exactly one of the two must be given."""
    if (tenant_id is None) == (not all_tenants):
        raise TenantError("Give either a tenant_id or all_tenants=True, not both or neither")
    session.info[TENANT_ID] = tenant_id
    session.info[ALL_TENANTS] = all_tenants


def _touches_tenant_tables(state: ORMExecuteState) -> bool:
    return any(issubclass(m.class_, TenantScoped) for m in state.all_mappers)


@event.listens_for(Session, "do_orm_execute")
def _filter_by_tenant(state: ORMExecuteState) -> None:
    if not (state.is_select or state.is_update or state.is_delete):
        return
    # Loads triggered by an earlier query (relationships, deferred columns) already carry
    # the criteria from that query, so only top-level statements are handled here.
    if state.is_column_load or state.is_relationship_load:
        return
    session = state.session
    if session.info.get(ALL_TENANTS):
        return
    tenant_id = session.info.get(TENANT_ID)
    if tenant_id is None:
        if _touches_tenant_tables(state):
            raise TenantError("This session has no tenant; refusing to query tenant data")
        return
    state.statement = state.statement.options(
        with_loader_criteria(
            TenantScoped,
            lambda cls: cls.tenant_id == tenant_id,
            include_aliases=True,  # also filter aliased copies of a table in self-joins
        )
    )


@event.listens_for(Session, "before_flush")
def _check_writes(session: Session, *_: object) -> None:
    if session.info.get(ALL_TENANTS):
        return
    tenant_id = session.info.get(TENANT_ID)
    for obj in session.new:
        if not isinstance(obj, TenantScoped):
            continue
        if tenant_id is None:
            raise TenantError("This session has no tenant; refusing to insert tenant data")
        if obj.tenant_id is None:
            obj.tenant_id = tenant_id  # stamp the session's tenant
        elif obj.tenant_id != tenant_id:
            raise TenantError(f"Refusing to insert a {type(obj).__name__} for another tenant")
    for obj in session.dirty:
        if isinstance(obj, TenantScoped) and obj.tenant_id != tenant_id:
            raise TenantError(f"Refusing to move a {type(obj).__name__} to another tenant")

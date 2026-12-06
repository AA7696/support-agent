"""Role-based access control: endpoints ask for a permission, roles grant permissions.

Endpoints never check `role == "admin"` themselves. Changing who may do what is then one
edit to this table, not a hunt through every route.
"""

from enum import StrEnum

from support_agent.db.models import UserRole


class Permission(StrEnum):
    READ_CONVERSATIONS = "conversations:read"
    APPROVE_ACTIONS = "actions:approve"  # refunds etc. waiting for a person (Step 6.2)
    MANAGE_USERS = "users:manage"


ROLE_PERMISSIONS: dict[UserRole, frozenset[Permission]] = {
    UserRole.VIEWER: frozenset({Permission.READ_CONVERSATIONS}),
    UserRole.AGENT: frozenset({Permission.READ_CONVERSATIONS, Permission.APPROVE_ACTIONS}),
    UserRole.ADMIN: frozenset(Permission),  # everything
}


def has_permission(role: UserRole, permission: Permission) -> bool:
    return permission in ROLE_PERMISSIONS[role]

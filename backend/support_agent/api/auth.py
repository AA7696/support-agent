"""POST /auth/login (email + password -> token) and GET /auth/me (who am I?)."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support_agent.api.deps import CurrentUser, get_session_factory, jwt_secret, token_lifetime
from support_agent.api.errors import NotAuthenticated
from support_agent.auth import passwords
from support_agent.auth.permissions import ROLE_PERMISSIONS, Permission
from support_agent.auth.tokens import create_token
from support_agent.auth.users import authenticate
from support_agent.db.models import UserRole
from support_agent.db.session import all_tenants_session

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    email: str = Field(max_length=255, examples=["agent@demo-store.example.com"])
    password: str = Field(min_length=1, max_length=passwords.MAX_LENGTH)


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Seconds until the token expires")


class Me(BaseModel):
    id: uuid.UUID
    email: str
    name: str
    role: UserRole
    tenant_id: uuid.UUID
    # So the dashboard can hide buttons the user can't use. The server still checks.
    permissions: list[Permission]


@router.post(
    "/login",
    responses={401: {"description": "Wrong email or password, or the account is disabled"}},
)
async def login(
    body: LoginRequest,
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> TokenResponse:
    # The tenant isn't known until we find the user, so this one lookup sees all tenants.
    async with all_tenants_session(factory=factory) as session:
        user = await authenticate(session, body.email, body.password)
    if user is None:
        # Same answer for unknown email, wrong password and disabled account.
        raise NotAuthenticated("invalid_credentials", "Wrong email or password")
    lifetime = token_lifetime()
    token = create_token(
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
        secret=jwt_secret(),
        expires_in=lifetime,
    )
    return TokenResponse(access_token=token, expires_in=int(lifetime.total_seconds()))


@router.get("/me", responses={401: {"description": "Not logged in"}})
async def me(user: CurrentUser) -> Me:
    return Me(
        id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        tenant_id=user.tenant_id,
        permissions=sorted(ROLE_PERMISSIONS[user.role]),
    )

"""FastAPI dependencies. Routes ask for these instead of importing globals, so tests can
swap them with app.dependency_overrides (the pattern from store_api).

The auth chain, run by FastAPI before the route, each step using the one before:

    Authorization header -> get_claims (valid token?) -> get_db (session for the token's
    tenant) -> get_current_user (account still active?) -> require(permission) (role allows?)

FastAPI runs each dependency once per request, so the route and get_current_user share the
same tenant session.
"""

from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import timedelta
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from support_agent.api.errors import Forbidden, NotAuthenticated
from support_agent.auth.permissions import Permission, has_permission
from support_agent.auth.tokens import MIN_SECRET_LENGTH, InvalidToken, TokenClaims, decode_token
from support_agent.config import settings
from support_agent.db.models import User
from support_agent.db.session import SessionFactory, engine, tenant_session
from support_agent.events import RedisEvents
from support_agent.queue import JobQueue, default_queue


def get_engine() -> AsyncEngine:
    return engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    return SessionFactory


def get_checkpointer(request: Request) -> AsyncPostgresSaver:
    """The agent runs' saved state (Step 5.2), opened once by the app's lifespan."""
    saver: AsyncPostgresSaver = request.app.state.checkpointer
    return saver


Checkpointer = Annotated[AsyncPostgresSaver, Depends(get_checkpointer)]


def get_events(request: Request) -> RedisEvents:
    """The conversations' live-update streams (Step 5.3), opened once by the lifespan."""
    events: RedisEvents = request.app.state.events
    return events


Events = Annotated[RedisEvents, Depends(get_events)]


def get_inbox_publisher(request: Request) -> RedisEvents | None:
    """The same streams, for routes that only announce a change to the inbox (Step 7.2).
    None when the app runs without its lifespan (tests): announcing is best effort."""
    return getattr(request.app.state, "events", None)


InboxPublisher = Annotated[RedisEvents | None, Depends(get_inbox_publisher)]


def get_queue() -> JobQueue:
    """The agent-runs queue (Step 5.1). Tests swap in a fake."""
    return default_queue()


def jwt_secret() -> str:
    """The signing secret, or an error if it's missing or too short. Checked at startup
    (api/app.py), so in a running server this never fails."""
    secret = settings.jwt_secret.get_secret_value() if settings.jwt_secret else ""
    if len(secret) < MIN_SECRET_LENGTH:
        raise RuntimeError(
            f"JWT_SECRET must be set to at least {MIN_SECRET_LENGTH} characters "
            "(see .env.example for how to generate one)"
        )
    return secret


def token_lifetime() -> timedelta:
    return timedelta(minutes=settings.jwt_expires_minutes)


# Reads "Authorization: Bearer <token>" and adds the Authorize button to /docs.
# auto_error=False: we raise our own 401 in our error shape instead of FastAPI's.
bearer = HTTPBearer(auto_error=False, description="The access_token from POST /auth/login")


async def get_claims(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> TokenClaims:
    if credentials is None:
        raise NotAuthenticated()
    try:
        return decode_token(credentials.credentials, secret=jwt_secret())
    except InvalidToken:
        # Expired, tampered, wrong audience...: one answer. Details would help an attacker.
        raise NotAuthenticated("invalid_token", "The token is invalid or has expired") from None


async def get_db(
    claims: Annotated[TokenClaims, Depends(get_claims)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> AsyncIterator[AsyncSession]:
    """A session limited to the token's tenant: the tenant filter from Step 2.1 does the
    rest, so routes can't see another tenant's rows even by guessing ids."""
    async with tenant_session(claims.tenant_id, factory=factory) as session:
        yield session


TenantDb = Annotated[AsyncSession, Depends(get_db)]


async def get_current_user(
    claims: Annotated[TokenClaims, Depends(get_claims)], db: TenantDb
) -> User:
    """The logged-in user, read fresh from the database on every request.

    So a deactivated or demoted user loses access now, not when the token expires. The
    lookup runs in the token's tenant, so a user id from another tenant finds nothing.
    """
    user = await db.get(User, claims.user_id)
    if user is None or not user.is_active:
        raise NotAuthenticated("invalid_token", "The token is invalid or has expired")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require(permission: Permission) -> Callable[..., Coroutine[Any, Any, User]]:
    """A dependency that lets the request through only if the user's role has `permission`.

    @router.get("/x")
    async def x(user: Annotated[User, Depends(require(Permission.READ_CONVERSATIONS))]):
    """

    async def check(user: CurrentUser) -> User:
        if not has_permission(user.role, permission):
            raise Forbidden("forbidden", f"Your role ({user.role.value}) can't do this")
        return user

    return check

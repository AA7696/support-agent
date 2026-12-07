"""POST /auth/login, GET /auth/me and the role checks, over HTTP."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx2 import AsyncClient
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support_agent.api.app import lifespan
from support_agent.auth import passwords
from support_agent.auth.tokens import create_token
from support_agent.config import settings
from support_agent.db.models import User, UserRole
from support_agent.db.session import all_tenants_session
from support_agent.events import READ_BLOCK_MS, READ_TIMEOUT, RedisEvents

from .conftest import PASSWORD, TEST_JWT_SECRET, Staff, login

pytestmark = pytest.mark.anyio


async def update_user(
    sessions: async_sessionmaker[AsyncSession], user: User, **changes: object
) -> None:
    async with all_tenants_session(factory=sessions) as s:
        row = await s.get_one(User, user.id)
        for name, value in changes.items():
            setattr(row, name, value)
        await s.commit()


# --- Login ---------------------------------------------------------------------------


async def test_login_returns_a_bearer_token(api: AsyncClient, staff: Staff) -> None:
    r = await api.post("/auth/login", json={"email": staff.agent_a.email, "password": PASSWORD})
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == settings.jwt_expires_minutes * 60
    assert body["access_token"].count(".") == 2  # header.payload.signature


async def test_login_ignores_email_case_and_spaces(api: AsyncClient, staff: Staff) -> None:
    email = f"  {staff.agent_a.email.upper()} "
    r = await api.post("/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200


async def test_every_failed_login_looks_the_same(api: AsyncClient, staff: Staff) -> None:
    """Wrong password, unknown email, disabled account, account without a password: one
    answer, so a caller can't find out which emails have accounts."""
    await update_user(staff.tenants.sessions, staff.viewer_a, is_active=False)
    await update_user(staff.tenants.sessions, staff.agent_b, password_hash=None)
    attempts = [
        (staff.agent_a.email, "wrong password"),
        ("nobody@nowhere.example.com", PASSWORD),
        (staff.viewer_a.email, PASSWORD),  # disabled
        (staff.agent_b.email, PASSWORD),  # no password set
    ]
    answers = []
    for email, password in attempts:
        r = await api.post("/auth/login", json={"email": email, "password": password})
        answers.append((r.status_code, r.json(), r.headers.get("www-authenticate")))
    assert answers[0] == (
        401,
        {"error": {"code": "invalid_credentials", "message": "Wrong email or password"}},
        "Bearer",
    )
    assert all(a == answers[0] for a in answers)


async def test_unknown_email_still_spends_hashing_time(
    api: AsyncClient, staff: Staff, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(passwords, "spend_verify_time", calls.append)
    r = await api.post("/auth/login", json={"email": "nobody@x.example.com", "password": "guess"})
    assert r.status_code == 401
    assert calls == ["guess"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"email": "a@b.c"},
        {"email": "a@b.c", "password": ""},
        {"email": "a@b.c", "password": "x" * 1025},
    ],
)
async def test_malformed_login_is_422(api: AsyncClient, body: dict[str, str]) -> None:
    r = await api.post("/auth/login", json=body)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_request"


async def test_passwords_are_stored_hashed(staff: Staff) -> None:
    async with all_tenants_session(factory=staff.tenants.sessions) as s:
        stored = (await s.get_one(User, staff.agent_a.id)).password_hash
    assert stored is not None and stored.startswith("$argon2id$")
    assert PASSWORD not in stored


async def test_login_upgrades_an_old_hash(api: AsyncClient, staff: Staff) -> None:
    weak = PasswordHash((Argon2Hasher(time_cost=1, memory_cost=8192),)).hash(PASSWORD)
    await update_user(staff.tenants.sessions, staff.agent_a, password_hash=weak)
    await login(api, staff.agent_a)
    async with all_tenants_session(factory=staff.tenants.sessions) as s:
        stored = (await s.get_one(User, staff.agent_a.id)).password_hash
    assert stored != weak
    assert stored is not None and passwords.verify_password(PASSWORD, stored) == (True, None)


# --- Tokens on requests ----------------------------------------------------------------


async def test_me_describes_the_logged_in_user(api: AsyncClient, staff: Staff) -> None:
    r = await api.get("/auth/me", headers=await login(api, staff.viewer_a))
    assert r.status_code == 200
    assert r.json() == {
        "id": str(staff.viewer_a.id),
        "email": "viewer@shop-a.example.com",
        "name": "Viewer",
        "role": "viewer",
        "tenant_id": str(staff.tenants.a.tenant.id),
        "permissions": ["conversations:read"],
    }


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic dXNlcjpwYXNz"}, {"Authorization": "Bearer"}],
    ids=["no header", "wrong scheme", "empty token"],
)
async def test_no_usable_token_is_401(api: AsyncClient, headers: dict[str, str]) -> None:
    r = await api.get("/auth/me", headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "not_authenticated"
    assert r.headers["www-authenticate"] == "Bearer"


async def test_bad_token_is_401(api: AsyncClient) -> None:
    r = await api.get("/auth/me", headers={"Authorization": "Bearer not.a.jwt"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_token"


async def test_expired_token_is_401(api: AsyncClient, staff: Staff) -> None:
    token = create_token(
        user_id=staff.agent_a.id,
        tenant_id=staff.agent_a.tenant_id,
        role=staff.agent_a.role,
        secret=TEST_JWT_SECRET,
        expires_in=timedelta(minutes=60),
        now=datetime.now(UTC) - timedelta(minutes=61),
    )
    r = await api.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_token"


async def test_deactivated_user_loses_access_at_once(api: AsyncClient, staff: Staff) -> None:
    """The token is still unexpired, but the user is read fresh on every request."""
    headers = await login(api, staff.agent_a)
    assert (await api.get("/auth/me", headers=headers)).status_code == 200
    await update_user(staff.tenants.sessions, staff.agent_a, is_active=False)
    assert (await api.get("/auth/me", headers=headers)).status_code == 401


async def test_token_with_a_user_from_another_tenant_finds_nobody(
    api: AsyncClient, staff: Staff
) -> None:
    """Shop-b's user id with shop-a's tenant id (only possible with the secret): the lookup
    runs in shop-a's tenant, so the user doesn't exist there."""
    token = create_token(
        user_id=staff.agent_b.id,
        tenant_id=staff.tenants.a.tenant.id,
        role=UserRole.ADMIN,
        secret=TEST_JWT_SECRET,
        expires_in=timedelta(minutes=5),
    )
    r = await api.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


# --- Roles -----------------------------------------------------------------------------


def decide_url() -> str:
    """Deciding an approval that doesn't exist: 404 once past the permission, 403 before."""
    return f"/approvals/{uuid.uuid4()}/decision"


APPROVE = {"action": "approve"}


async def test_viewer_cannot_approve_actions(api: AsyncClient, staff: Staff) -> None:
    r = await api.post(decide_url(), json=APPROVE, headers=await login(api, staff.viewer_a))
    assert r.status_code == 403
    assert r.json() == {
        "error": {"code": "forbidden", "message": "Your role (viewer) can't do this"}
    }


@pytest.mark.parametrize("who", ["agent_a", "admin_a"])
async def test_agent_and_admin_can_approve_actions(
    api: AsyncClient, staff: Staff, who: str
) -> None:
    user: User = getattr(staff, who)
    r = await api.post(decide_url(), json=APPROVE, headers=await login(api, user))
    assert r.status_code == 404  # past the permission check: there's just no such approval
    assert r.json()["error"]["code"] == "approval_not_found"


async def test_demoted_user_loses_the_permission_at_once(api: AsyncClient, staff: Staff) -> None:
    """The token still says "agent", but the database's current role decides."""
    headers = await login(api, staff.agent_a)
    assert (await api.post(decide_url(), json=APPROVE, headers=headers)).status_code == 404
    await update_user(staff.tenants.sessions, staff.agent_a, role=UserRole.VIEWER)
    assert (await api.post(decide_url(), json=APPROVE, headers=headers)).status_code == 403


# --- Startup ---------------------------------------------------------------------------


@pytest.mark.parametrize("secret", [None, "change-me", "x" * 31])
async def test_api_refuses_to_start_without_a_proper_secret(
    monkeypatch: pytest.MonkeyPatch, secret: str | None
) -> None:
    monkeypatch.setattr(settings, "jwt_secret", SecretStr(secret) if secret else None)
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        async with lifespan(FastAPI()):
            pass


async def test_api_starts_with_a_proper_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "jwt_secret", SecretStr(TEST_JWT_SECRET))
    app = FastAPI()
    async with lifespan(app):  # on exit it disposes the app's engine: harmless here
        # What the routes read: the checkpoints (5.2) and the live-update streams (5.3),
        # whose socket outlasts the reads that wait for news.
        assert app.state.checkpointer is not None
        assert isinstance(app.state.events, RedisEvents)
        timeout = app.state.events.redis.connection_pool.connection_kwargs["socket_timeout"]
        assert timeout == READ_TIMEOUT > READ_BLOCK_MS / 1000

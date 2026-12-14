"""create_user() and the support-create-user command."""

import argparse
from collections.abc import Callable

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support_agent.auth import cli, passwords
from support_agent.auth.users import UserError, create_user, normalize_email
from support_agent.db.models import User, UserRole
from support_agent.db.session import all_tenants_session

from .conftest import PASSWORD, TwoTenants

pytestmark = pytest.mark.anyio


async def make(sessions: async_sessionmaker[AsyncSession], **overrides: object) -> User:
    fields: dict[str, object] = {
        "tenant_slug": "shop-a",
        "email": "New.Person@Shop-A.example.com",
        "name": " New Person ",
        "role": UserRole.VIEWER,
        "password": PASSWORD,
    } | overrides
    async with all_tenants_session(factory=sessions) as s:
        return await create_user(s, **fields)  # type: ignore[arg-type]


def test_emails_are_normalized() -> None:
    assert normalize_email("  Riya@Shop.COM ") == "riya@shop.com"


async def test_create_user(two_tenants: TwoTenants) -> None:
    user = await make(two_tenants.sessions)
    assert user.tenant_id == two_tenants.a.tenant.id
    assert (user.email, user.name, user.role) == (
        "new.person@shop-a.example.com",
        "New Person",
        UserRole.VIEWER,
    )
    assert user.is_active
    assert user.password_hash is not None
    assert passwords.verify_password(PASSWORD, user.password_hash)[0]


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"tenant_slug": "no-such-shop"}, "No tenant"),
        ({"email": "agent@SHOP-A.example.com"}, "already exists"),  # the fixture's agent
        ({"email": "not-an-email"}, "not an email"),
        ({"password": "x" * (passwords.MIN_LENGTH - 1)}, "12 to 1024"),
        ({"password": "x" * (passwords.MAX_LENGTH + 1)}, "12 to 1024"),
    ],
)
async def test_create_user_refuses(
    two_tenants: TwoTenants, overrides: dict[str, object], problem: str
) -> None:
    with pytest.raises(UserError, match=problem):
        await make(two_tenants.sessions, **overrides)


async def test_the_seeded_demo_store_tenant_takes_users(two_tenants: TwoTenants) -> None:
    """The version 1 tenant from the seed migration is the command's default."""
    user = await make(two_tenants.sessions, tenant_slug="demo-store")
    assert str(user.tenant_id) == "d90c35a4-fae9-4cbb-9aaf-8344b55319f1"


# --- The command ------------------------------------------------------------------


def fake_getpass(*answers: str) -> Callable[[str], str]:
    queue = list(answers)
    return lambda prompt: queue.pop(0)


ARGS = [
    "--email",
    "boss@shop-a.example.com",
    "--name",
    "Boss",
    "--role",
    "admin",
    "--tenant",
    "shop-a",
]


async def test_command_creates_the_user(
    two_tenants: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("getpass.getpass", fake_getpass(PASSWORD, PASSWORD))
    message = await cli.run(cli.parse_args(ARGS), two_tenants.sessions)
    assert message.startswith("Created admin boss@shop-a.example.com in tenant shop-a")
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        user = await s.scalar(select(User).where(User.email == "boss@shop-a.example.com"))
    assert user is not None and user.role == UserRole.ADMIN


async def test_command_refuses_passwords_that_differ(
    two_tenants: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("getpass.getpass", fake_getpass(PASSWORD, PASSWORD + "x"))
    with pytest.raises(UserError, match="don't match"):
        await cli.run(cli.parse_args(ARGS), two_tenants.sessions)


async def test_command_reads_the_password_from_an_environment_variable(
    two_tenants: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unattended (Step 9.4): no prompt; the variable ECS fills from SSM."""
    monkeypatch.setattr("getpass.getpass", fake_getpass())  # any prompt would fail
    monkeypatch.setenv("STAFF_PASSWORD", PASSWORD)
    args = cli.parse_args([*ARGS, "--password-env", "STAFF_PASSWORD"])
    assert (await cli.run(args, two_tenants.sessions)).startswith("Created admin")


async def test_command_refuses_an_empty_password_variable(
    two_tenants: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STAFF_PASSWORD", raising=False)
    args = cli.parse_args([*ARGS, "--password-env", "STAFF_PASSWORD"])
    with pytest.raises(UserError, match="STAFF_PASSWORD is empty or not set"):
        await cli.run(args, two_tenants.sessions)


async def test_if_missing_leaves_an_existing_user_alone(
    two_tenants: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running "Environment up" twice mustn't fail, or change the existing password."""
    monkeypatch.setattr("getpass.getpass", fake_getpass())  # not even asked
    args = cli.parse_args(
        ["--email", "Agent@shop-a.example.com", "--name", "X", "--role", "admin", "--if-missing"]
    )
    message = await cli.run(args, two_tenants.sessions)
    assert message == "agent@shop-a.example.com already exists; nothing changed"
    async with all_tenants_session(factory=two_tenants.sessions) as s:
        agent = await s.scalar(select(User).where(User.email == "agent@shop-a.example.com"))
    assert agent is not None and agent.role != UserRole.ADMIN


async def test_without_if_missing_an_existing_user_is_an_error(
    two_tenants: TwoTenants, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STAFF_PASSWORD", PASSWORD)
    args = cli.parse_args(
        [
            "--email",
            "agent@shop-a.example.com",
            "--name",
            "X",
            "--role",
            "admin",
            "--password-env",
            "STAFF_PASSWORD",
        ]
    )
    with pytest.raises(UserError, match="already exists"):
        await cli.run(args, two_tenants.sessions)


def test_command_rejects_an_unknown_role() -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(["--email", "a@b.c", "--name", "A", "--role", "superuser"])


def test_tenant_defaults_to_demo_store() -> None:
    assert cli.parse_args(ARGS[:6]).tenant == "demo-store"


def test_main_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """main() turns run()'s outcome into a message and an exit code."""

    async def works(args: argparse.Namespace, factory: object) -> str:
        return "Created it"

    async def fails(args: argparse.Namespace, factory: object) -> str:
        raise UserError("No tenant 'x'")

    monkeypatch.setattr(cli, "run", works)
    assert cli.main(ARGS) == 0
    assert capsys.readouterr().out.strip() == "Created it"

    monkeypatch.setattr(cli, "run", fails)
    assert cli.main(ARGS) == 1
    assert capsys.readouterr().err.strip() == "error: No tenant 'x'"

"""`uv run support-create-user`: add a staff member (also how the first admin is made).

    uv run support-create-user --email admin@demo-store.example.com --name "Asha" --role admin

The password is asked for twice and never echoed, so it doesn't end up in the shell history.
"""

import argparse
import asyncio
import getpass
import sys

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support_agent.auth.users import UserError, create_user
from support_agent.db.models import UserRole
from support_agent.db.session import SessionFactory, all_tenants_session, engine


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="support-create-user", description=__doc__.split("\n")[0])
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--role", required=True, choices=[r.value for r in UserRole])
    parser.add_argument("--tenant", default="demo-store", help="tenant slug (default: %(default)s)")
    return parser.parse_args(argv)


def ask_password() -> str:
    first = getpass.getpass("Password: ")
    if getpass.getpass("Repeat it: ") != first:
        raise UserError("The passwords don't match")
    return first


async def run(args: argparse.Namespace, factory: async_sessionmaker[AsyncSession]) -> str:
    password = ask_password()
    async with all_tenants_session(factory=factory) as session:
        user = await create_user(
            session,
            tenant_slug=args.tenant,
            email=args.email,
            name=args.name,
            role=UserRole(args.role),
            password=password,
        )
    return f"Created {user.role.value} {user.email} in tenant {args.tenant} (id {user.id})"


def main(
    argv: list[str] | None = None, factory: async_sessionmaker[AsyncSession] = SessionFactory
) -> int:
    """The exit code: 0 created, 1 refused. The script wrapper passes it to sys.exit()."""
    args = parse_args(argv)

    async def run_and_close() -> str:
        try:
            return await run(args, factory)
        finally:
            await engine.dispose()

    try:
        # Selector loop: psycopg's async mode can't use Windows' default loop (D-025).
        print(asyncio.run(run_and_close(), loop_factory=asyncio.SelectorEventLoop))
    except UserError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0

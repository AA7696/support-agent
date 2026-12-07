"""`uv run support-customer-token`: mint a customer token, as the shop's site would (6.3).

    uv run support-customer-token --email riya@example.com --minutes 60

For trying the api by hand until the store page and chat widget (Step 7.1) mint them.
It signs with the tenant's own customer-token secret, found through the tenant's
reference (CUSTOMER_TOKEN_SECRET in .env for demo-store).
"""

import argparse
import asyncio
import sys
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support_agent.agents.store_client import SecretNotFound, resolve_secret
from support_agent.auth.customer_tokens import MAX_LIFETIME, create_customer_token
from support_agent.db.models import Tenant
from support_agent.db.session import SessionFactory, all_tenants_session, engine


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="support-customer-token", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--email", required=True)
    parser.add_argument("--name")
    parser.add_argument("--tenant", default="demo-store", help="tenant slug (default: %(default)s)")
    parser.add_argument("--minutes", type=int, default=60, help="lifetime (default: %(default)s)")
    return parser.parse_args(argv)


async def mint(args: argparse.Namespace, factory: async_sessionmaker[AsyncSession]) -> str:
    async with all_tenants_session(factory=factory) as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == args.tenant))
    if tenant is None:
        raise LookupError(f"no tenant {args.tenant!r}")
    return create_customer_token(
        email=args.email,
        tenant_slug=tenant.slug,
        secret=resolve_secret(tenant.customer_token_secret_ref),
        expires_in=timedelta(minutes=args.minutes),
        name=args.name,
    )


def main(
    argv: list[str] | None = None, factory: async_sessionmaker[AsyncSession] = SessionFactory
) -> int:
    args = parse_args(argv)
    if not 0 < args.minutes <= MAX_LIFETIME.total_seconds() / 60:
        print("error: --minutes must be between 1 and 1440", file=sys.stderr)
        return 1

    async def run_and_close() -> str:
        try:
            return await mint(args, factory)
        finally:
            await engine.dispose()

    try:
        # Selector loop: psycopg's async mode can't use Windows' default loop (D-025).
        print(asyncio.run(run_and_close(), loop_factory=asyncio.SelectorEventLoop))
    except (LookupError, SecretNotFound, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0

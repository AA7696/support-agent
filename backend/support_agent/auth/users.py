"""Staff accounts: checking a login and creating a user. No HTTP here."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from support_agent.auth import passwords
from support_agent.db.models import Tenant, User, UserRole


class UserError(Exception):
    """Creating a user failed for a reason the person running the command should see."""


def normalize_email(email: str) -> str:
    """One spelling per address, so "Riya@Shop.com " and "riya@shop.com" are one account."""
    return email.strip().lower()


async def authenticate(session: AsyncSession, email: str, password: str) -> User | None:
    """The user if the email and password match an active account, otherwise None.

    `session` must be an all_tenants_session(): at login the tenant isn't known yet, only
    the email (which is why emails are unique across all tenants).

    Unknown email, wrong password and deactivated account all return None, and take about
    the same time, so a caller can't tell which one it was.
    """
    user = await session.scalar(select(User).where(User.email == normalize_email(email)))
    if user is None or user.password_hash is None:
        passwords.spend_verify_time(password)
        return None
    matches, new_hash = passwords.verify_password(password, user.password_hash)
    if not matches or not user.is_active:
        return None
    if new_hash is not None:  # stored with older hash settings: upgrade it now
        user.password_hash = new_hash
        await session.commit()
    return user


async def create_user(
    session: AsyncSession,
    *,
    tenant_slug: str,
    email: str,
    name: str,
    role: UserRole,
    password: str,
) -> User:
    """Add a staff member to a tenant. `session` must be an all_tenants_session()."""
    email = normalize_email(email)
    if "@" not in email:
        raise UserError(f"{email!r} is not an email address")
    if not passwords.MIN_LENGTH <= len(password) <= passwords.MAX_LENGTH:
        raise UserError(
            f"The password must be {passwords.MIN_LENGTH} to {passwords.MAX_LENGTH} characters"
        )
    tenant = await session.scalar(select(Tenant).where(Tenant.slug == tenant_slug))
    if tenant is None:
        raise UserError(f"No tenant {tenant_slug!r}")
    if await session.scalar(select(User.id).where(User.email == email)):
        raise UserError(f"A user with email {email!r} already exists")

    user = User(
        tenant_id=tenant.id,
        email=email,
        name=name.strip(),
        role=role,
        password_hash=passwords.hash_password(password),
        is_active=True,
    )
    session.add(user)
    await session.commit()
    return user

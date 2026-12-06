"""Login tokens: JWTs signed with HS256.

A JWT is `header.payload.signature`, each part base64. Anyone can read the payload, so it
holds ids only, never secrets. Nobody can *change* it without the secret: a single edited
character breaks the signature. It can't be revoked before `exp`, so it's short-lived.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

from support_agent.db.models import UserRole

ALGORITHM = "HS256"
# Who the token is for. Customer chat may get tokens of its own later (O-5); a different
# audience means a customer's token can never pass as a staff token, even with one secret.
AUDIENCE = "staff"
MIN_SECRET_LENGTH = 32  # HS256 wants a key of at least 256 bits


class InvalidToken(Exception):
    """Missing, malformed, tampered with, expired or for someone else."""


@dataclass(frozen=True)
class TokenClaims:
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    role: UserRole  # informational (e.g. for the dashboard); access checks use the database
    expires_at: datetime


def create_token(
    *,
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    role: UserRole,
    secret: str,
    expires_in: timedelta,
    now: datetime | None = None,
) -> str:
    issued = now or datetime.now(UTC)
    payload = {
        "sub": str(user_id),  # "subject": who this token is about
        "tid": str(tenant_id),  # sets the tenant filter for every request
        "role": role.value,
        "aud": AUDIENCE,
        "iat": issued,  # issued at
        "exp": issued + expires_in,  # PyJWT turns datetimes into Unix seconds
    }
    return jwt.encode(payload, secret, algorithm=ALGORITHM)


def decode_token(token: str, *, secret: str) -> TokenClaims:
    try:
        payload = jwt.decode(
            token,
            secret,
            # Only HS256. Accepting whatever the header says allows the classic attacks:
            # "alg": "none" (no signature at all) or swapping in another algorithm.
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            options={"require": ["sub", "tid", "role", "aud", "iat", "exp"]},
        )
        return TokenClaims(
            user_id=uuid.UUID(payload["sub"]),
            tenant_id=uuid.UUID(payload["tid"]),
            role=UserRole(payload["role"]),
            expires_at=datetime.fromtimestamp(payload["exp"], UTC),
        )
    except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
        # One exception for every failure: callers answer 401 the same way for all of them.
        raise InvalidToken(str(exc)) from exc

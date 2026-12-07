"""Customer tokens (Step 6.3): how a customer proves who they are before a message is
saved or any model runs (D-040, settles O-5).

The customer is already logged in on the shop's own site. The shop's backend signs a
short-lived token saying "this browser is riya@example.com, for shop demo-store", with a
secret it shares with us (one per tenant; the tenant row holds only a reference to it).
The chat widget sends the token with each message; the api checks the signature and
takes the customer's email from it, never from the request body. Intercom and Zendesk
call this "identity verification".

The audience is "customer", the staff tokens' is "staff" (auth/tokens.py): even signed
with the same secret, one can never pass as the other. Every identity check later on
(whose order is it?) trusts only this email.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

from support_agent.auth.tokens import ALGORITHM, MIN_SECRET_LENGTH, InvalidToken

AUDIENCE = "customer"
# A token the shop signed for a day or more is refused: they are meant to be minted for
# each chat session and expire within minutes or hours.
MAX_LIFETIME = timedelta(hours=24)


@dataclass(frozen=True)
class CustomerClaims:
    email: str  # lower-cased
    tenant_slug: str
    name: str | None
    expires_at: datetime


def create_customer_token(
    *,
    email: str,
    tenant_slug: str,
    secret: str,
    expires_in: timedelta,
    name: str | None = None,
    now: datetime | None = None,
) -> str:
    """What the shop's backend does (and `support-customer-token` for local testing)."""
    if len(secret) < MIN_SECRET_LENGTH:
        raise ValueError(f"the secret must be at least {MIN_SECRET_LENGTH} characters")
    issued = now or datetime.now(UTC)
    payload: dict[str, object] = {
        "sub": email.strip().lower(),  # the customer
        "tenant": tenant_slug,  # the shop it was signed for
        "aud": AUDIENCE,
        "iat": issued,
        "exp": issued + expires_in,
    }
    if name:
        payload["name"] = name
    return jwt.encode(payload, secret, algorithm=ALGORITHM)


def decode_customer_token(token: str, *, secret: str, tenant_slug: str) -> CustomerClaims:
    """The checked claims, or InvalidToken: bad signature, expired, another audience,
    another shop, or signed for too long."""
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],  # never what the header says ("alg": "none")
            audience=AUDIENCE,
            options={"require": ["sub", "tenant", "aud", "iat", "exp"]},
        )
        if payload["tenant"] != tenant_slug:
            raise InvalidToken("signed for another shop")
        if payload["exp"] - payload["iat"] > MAX_LIFETIME.total_seconds():
            raise InvalidToken("signed for too long")
        email = str(payload["sub"]).strip().lower()
        if "@" not in email:
            raise InvalidToken("the subject is not an email")
        name = payload.get("name")
        return CustomerClaims(
            email=email,
            tenant_slug=tenant_slug,
            name=str(name)[:120] if name else None,
            expires_at=datetime.fromtimestamp(payload["exp"], UTC),
        )
    except (jwt.InvalidTokenError, ValueError, TypeError, KeyError) as exc:
        raise InvalidToken(str(exc)) from exc

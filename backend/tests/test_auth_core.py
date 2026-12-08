"""Passwords, tokens and the permission table, without HTTP or a database."""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from support_agent.auth import passwords
from support_agent.auth.permissions import ROLE_PERMISSIONS, Permission, has_permission
from support_agent.auth.tokens import AUDIENCE, InvalidToken, create_token, decode_token
from support_agent.db.models import UserRole

from .conftest import PASSWORD, TEST_JWT_SECRET, password_hash

# --- Passwords ----------------------------------------------------------------------


def test_the_hash_is_argon2id_and_not_the_password() -> None:
    hashed = password_hash()
    assert hashed.startswith("$argon2id$")
    assert PASSWORD not in hashed


def test_same_password_gives_different_hashes() -> None:
    """A random salt per hash: equal passwords don't show up as equal hashes."""
    assert passwords.hash_password(PASSWORD) != passwords.hash_password(PASSWORD)


def test_verify_accepts_the_right_password_only() -> None:
    assert passwords.verify_password(PASSWORD, password_hash()) == (True, None)
    assert passwords.verify_password(PASSWORD + "!", password_hash())[0] is False


def test_a_hash_with_weaker_settings_gets_a_replacement() -> None:
    weak = PasswordHash((Argon2Hasher(time_cost=1, memory_cost=8192),)).hash(PASSWORD)
    matches, new_hash = passwords.verify_password(PASSWORD, weak)
    assert matches
    assert new_hash is not None and new_hash != weak
    assert passwords.verify_password(PASSWORD, new_hash) == (True, None)


# --- Tokens -------------------------------------------------------------------------

USER_ID, TENANT_ID = uuid.uuid4(), uuid.uuid4()
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def make_token(
    *, now: datetime | None = None, secret: str = TEST_JWT_SECRET, minutes: int = 60
) -> str:
    return create_token(
        user_id=USER_ID,
        tenant_id=TENANT_ID,
        role=UserRole.AGENT,
        secret=secret,
        expires_in=timedelta(minutes=minutes),
        now=now,
    )


def payload_of(token: str) -> dict[str, object]:
    """What anyone can read without the secret: the middle part, base64."""
    middle = token.split(".")[1]
    return dict(json.loads(base64.urlsafe_b64decode(middle + "=" * (-len(middle) % 4))))


def test_token_round_trip() -> None:
    claims = decode_token(make_token(), secret=TEST_JWT_SECRET)
    assert (claims.user_id, claims.tenant_id, claims.role) == (USER_ID, TENANT_ID, UserRole.AGENT)


def test_payload_is_readable_but_holds_no_secrets() -> None:
    payload = payload_of(make_token(now=NOW))
    assert payload == {
        "sub": str(USER_ID),
        "tid": str(TENANT_ID),
        "role": "agent",
        "aud": AUDIENCE,
        "iat": int(NOW.timestamp()),
        "exp": int((NOW + timedelta(hours=1)).timestamp()),
    }


def test_expired_token_is_refused() -> None:
    old = make_token(now=datetime.now(UTC) - timedelta(minutes=61))
    with pytest.raises(InvalidToken, match="expired"):
        decode_token(old, secret=TEST_JWT_SECRET)


def test_edited_payload_breaks_the_signature() -> None:
    """Turn "agent" into "admin" without the secret: the signature no longer matches."""
    header, _, signature = make_token().split(".")
    payload = payload_of(make_token())
    payload["role"] = "admin"
    forged_middle = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    with pytest.raises(InvalidToken, match="Signature"):
        decode_token(f"{header}.{forged_middle}.{signature}", secret=TEST_JWT_SECRET)


def test_token_signed_with_another_secret_is_refused() -> None:
    other = make_token(secret="some-other-secret-that-is-also-32-characters")
    with pytest.raises(InvalidToken):
        decode_token(other, secret=TEST_JWT_SECRET)


def test_alg_none_token_is_refused() -> None:
    """The classic attack: an unsigned token whose header says "alg": "none"."""
    unsigned = jwt.encode(payload_of(make_token()), key=None, algorithm="none")
    with pytest.raises(InvalidToken):
        decode_token(unsigned, secret=TEST_JWT_SECRET)


def test_token_for_another_audience_is_refused() -> None:
    payload = payload_of(make_token()) | {"aud": "customer"}
    customer_token = jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")
    with pytest.raises(InvalidToken, match="Audience"):
        decode_token(customer_token, secret=TEST_JWT_SECRET)


@pytest.mark.parametrize("claim", ["sub", "tid", "role", "exp"])
def test_token_missing_a_claim_is_refused(claim: str) -> None:
    payload = payload_of(make_token())
    del payload[claim]
    with pytest.raises(InvalidToken):
        decode_token(
            jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256"), secret=TEST_JWT_SECRET
        )


@pytest.mark.parametrize(("claim", "value"), [("sub", "not-a-uuid"), ("role", "superuser")])
def test_token_with_a_bad_value_is_refused(claim: str, value: str) -> None:
    payload = payload_of(make_token()) | {claim: value}
    with pytest.raises(InvalidToken):
        decode_token(
            jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256"), secret=TEST_JWT_SECRET
        )


@pytest.mark.parametrize("garbage", ["", "abc", "a.b.c", "Bearer x.y.z"])
def test_garbage_is_refused(garbage: str) -> None:
    with pytest.raises(InvalidToken):
        decode_token(garbage, secret=TEST_JWT_SECRET)


# --- Permissions --------------------------------------------------------------------


def test_every_role_has_an_entry() -> None:
    assert set(ROLE_PERMISSIONS) == set(UserRole)


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        (UserRole.VIEWER, {Permission.READ_CONVERSATIONS}),
        (UserRole.AGENT, {Permission.READ_CONVERSATIONS, Permission.HANDLE_CONVERSATIONS}),
        (UserRole.ADMIN, set(Permission)),
    ],
)
def test_role_permissions(role: UserRole, allowed: set[Permission]) -> None:
    for permission in Permission:
        assert has_permission(role, permission) == (permission in allowed), (role, permission)

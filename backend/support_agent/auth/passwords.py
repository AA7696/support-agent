"""Password hashing with Argon2id (pwdlib, as in FastAPI's docs).

A hash is one-way: we store `$argon2id$v=19$m=65536,t=3,p=4$<salt>$<hash>` and, at login,
hash what was typed and compare. The salt is random per password, so two users with the
same password get different hashes. Argon2 is deliberately slow and memory-hungry: fine
for one login, hopeless for billions of guesses against a stolen database.
"""

from functools import cache

from pwdlib import PasswordHash

# Argon2id with pwdlib's current recommended settings.
_hasher = PasswordHash.recommended()

# No composition rules (NIST SP 800-63B): length matters, "P@ssw0rd!" doesn't.
MIN_LENGTH = 12
# Hashing a megabyte-long "password" would burn CPU for nothing; refuse it before hashing.
MAX_LENGTH = 1024


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> tuple[bool, str | None]:
    """(matches, new_hash). new_hash is set when the stored hash used older, weaker settings:
    the caller saves it, so hashes upgrade themselves as people log in."""
    return _hasher.verify_and_update(password, password_hash)


@cache
def _dummy_hash() -> str:
    return _hasher.hash("not a real password, only here to spend the same time")


def spend_verify_time(password: str) -> None:
    """Do the same work as a real check, for logins with an unknown email. Otherwise an
    unknown email answers in ~1 ms and a known one in ~50 ms, and the timing alone tells
    an attacker which emails have accounts."""
    _hasher.verify(password, _dummy_hash())

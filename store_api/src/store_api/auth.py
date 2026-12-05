"""Service-to-service authentication: a shared bearer token."""

import secrets
from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from store_api.config import settings
from store_api.errors import Unauthorized

# auto_error=False: we raise our own error so the body has the usual shape.
# HTTPBearer also tells the OpenAPI docs to show an "Authorize" button.
bearer = HTTPBearer(auto_error=False, description="The store's service token (STORE_API_TOKEN)")


def require_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    expected = settings.store_api_token
    # compare_digest takes the same time however many characters match, so an
    # attacker can't guess the token one character at a time by timing responses.
    if (
        credentials is None
        or expected is None
        or not secrets.compare_digest(
            credentials.credentials.encode(), expected.get_secret_value().encode()
        )
    ):
        raise Unauthorized(
            "unauthorized",
            "Missing or invalid service token",
            headers={"WWW-Authenticate": "Bearer"},
        )

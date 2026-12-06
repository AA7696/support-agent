"""The support system's only way into the store: store-api over HTTP (Step 3.3).

We never import store_api's code. To this backend the store is someone else's system,
known only by its HTTP contract (D-023), the way it would know Shopify's API.

What callers get back:
- the reply's JSON on 200;
- OrderNotFound on 404 (a normal answer: the customer may have mistyped the number);
- StoreUnavailable for everything else: down, too slow, a bad token, a 5xx. The caller
  tells the customer it couldn't check; the details go to our log, never to the model.
"""

import logging
import os
from types import TracebackType
from typing import Any, Self

import httpx2
from dotenv import dotenv_values

from support_agent.config import REPO_ROOT_ENV

logger = logging.getLogger(__name__)

# Give up connecting after 3 s and on the whole request after 10 s: a customer is waiting.
TIMEOUT = httpx2.Timeout(10.0, connect=3.0)

# The version 1 tenant's token reference (seeded by migration seed_v1_tenant).
DEFAULT_STORE_TOKEN_REF = "STORE_API_TOKEN"


class OrderNotFound(Exception):
    """store-api has no order with this number."""


class StoreUnavailable(Exception):
    """store-api couldn't give an answer. The message is for our logs, not the model."""


class SecretNotFound(Exception):
    """A secret reference points at nothing."""


def resolve_secret(ref: str) -> str:
    """The value behind a secret reference, e.g. "STORE_API_TOKEN" -> the token.

    The database stores only references (D-025). Today a reference is an environment
    variable name, with the repo's .env as the local-dev fallback (pydantic-settings reads
    .env into Settings, not into os.environ). Phase 9 can look in AWS Secrets Manager
    here instead, and nothing else changes.
    """
    value = os.environ.get(ref) or dotenv_values(REPO_ROOT_ENV).get(ref)
    if not value:
        raise SecretNotFound(f"secret {ref!r} is not set (environment or .env)")
    return value


class StoreClient:
    """store-api's read endpoints. Use as `async with StoreClient(url, token) as store:`,
    so the connection pool is closed afterwards. Tests pass an httpx2.MockTransport."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        timeout: httpx2.Timeout = TIMEOUT,
    ):
        self._http = httpx2.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._http.aclose()

    async def get_order(self, order_number: str) -> dict[str, Any]:
        return await self._get(f"/orders/{order_number}")

    async def get_shipments(self, order_number: str) -> dict[str, Any]:
        return await self._get(f"/orders/{order_number}/shipments")

    async def get_payments(self, order_number: str) -> dict[str, Any]:
        return await self._get(f"/orders/{order_number}/payments")

    async def _get(self, path: str) -> dict[str, Any]:
        response = await self._send(path)
        if response.status_code == 200:
            data: dict[str, Any] = response.json()
            return data
        if response.status_code == 404:
            raise OrderNotFound(path)
        code = _error_code(response)
        if response.status_code == 401:
            # Our misconfiguration, not the customer's problem: shout in the log.
            logger.error("store-api rejected our token (%s); check STORE_API_TOKEN", code)
        else:
            logger.warning("store-api GET %s answered %s (%s)", path, response.status_code, code)
        raise StoreUnavailable(f"HTTP {response.status_code} ({code}) for GET {path}")

    async def _send(self, path: str) -> httpx2.Response:
        """GET with one retry if the connection couldn't be made. Safe for a GET, and the
        request never reached the store anyway. A read timeout isn't retried: the store
        is slow, and waiting twice as long helps nobody."""
        for attempt in (1, 2):
            try:
                return await self._http.get(path)
            except (httpx2.ConnectError, httpx2.ConnectTimeout) as exc:
                if attempt == 1:
                    logger.info("store-api connection failed (%s); retrying once", exc)
                    continue
                logger.warning("store-api unreachable at %s: %s", self._http.base_url, exc)
                raise StoreUnavailable(f"can't connect: {exc}") from exc
            except httpx2.HTTPError as exc:  # read timeout, broken connection...
                logger.warning("store-api GET %s failed: %r", path, exc)
                raise StoreUnavailable(f"request failed: {exc!r}") from exc
        raise AssertionError("unreachable")  # pragma: no cover


def _error_code(response: httpx2.Response) -> str:
    """The `error.code` from store-api's error shape, or "?" if the body isn't one."""
    try:
        return str(response.json()["error"]["code"])
    except (ValueError, KeyError, TypeError):
        return "?"

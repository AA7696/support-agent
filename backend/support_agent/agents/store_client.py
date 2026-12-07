"""The support system's only way into the store: store-api over HTTP (Step 3.3).

We never import store_api's code. To this backend the store is someone else's system,
known only by its HTTP contract (D-023), the way it would know Shopify's API.

What callers get back:
- the reply's JSON on 200;
- OrderNotFound on 404 (a normal answer: the customer may have mistyped the number);
- StoreConflict on 409 from an action (Step 6.1): the order's state doesn't allow it,
  e.g. `cannot_cancel` or `exceeds_refundable`. Also a normal answer to explain;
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


class StoreConflict(Exception):
    """store-api refused an action because of the order's state (HTTP 409)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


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
    """store-api's endpoints: three reads and, since Step 6.1, two actions (cancel and
    refund) that only the policy-checked tools call. Use as `async with StoreClient(url, token) as store:`,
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

    async def cancel_order(self, order_number: str) -> dict[str, Any]:
        """Cancel an order that hasn't shipped; the store refunds anything paid."""
        return await self._call("POST", f"/orders/{order_number}/cancel")

    async def create_refund(
        self, order_number: str, amount_paise: int | None, reason: str, idempotency_key: str
    ) -> dict[str, Any]:
        """Refund `amount_paise`, or everything still refundable if None. The same key and
        amount again returns the first refund instead of refunding twice (D-023)."""
        body: dict[str, Any] = {"reason": reason}
        if amount_paise is not None:
            body["amount_paise"] = amount_paise
        return await self._call(
            "POST",
            f"/orders/{order_number}/refunds",
            json=body,
            headers={"Idempotency-Key": idempotency_key},
        )

    async def _get(self, path: str) -> dict[str, Any]:
        return await self._call("GET", path)

    async def _call(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        response = await self._send(method, path, json=json, headers=headers)
        if response.status_code in (200, 201):
            data: dict[str, Any] = response.json()
            return data
        if response.status_code == 404:
            raise OrderNotFound(path)
        code = _error_code(response)
        if response.status_code == 409:
            raise StoreConflict(code, _error_message(response))
        if response.status_code == 401:
            # Our misconfiguration, not the customer's problem: shout in the log.
            logger.error("store-api rejected our token (%s); check STORE_API_TOKEN", code)
        else:
            logger.warning(
                "store-api %s %s answered %s (%s)", method, path, response.status_code, code
            )
        raise StoreUnavailable(f"HTTP {response.status_code} ({code}) for {method} {path}")

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx2.Response:
        """Send with one retry if the connection couldn't be made: the request never
        reached the store, so even an action is safe to send again (and a refund carries
        its idempotency key anyway). A read timeout isn't retried: the store is slow, and
        waiting twice as long helps nobody; for an action it may also have happened."""
        for attempt in (1, 2):
            try:
                return await self._http.request(method, path, json=json, headers=headers)
            except (httpx2.ConnectError, httpx2.ConnectTimeout) as exc:
                if attempt == 1:
                    logger.info("store-api connection failed (%s); retrying once", exc)
                    continue
                logger.warning("store-api unreachable at %s: %s", self._http.base_url, exc)
                raise StoreUnavailable(f"can't connect: {exc}") from exc
            except httpx2.HTTPError as exc:  # read timeout, broken connection...
                logger.warning("store-api %s %s failed: %r", method, path, exc)
                raise StoreUnavailable(f"request failed: {exc!r}") from exc
        raise AssertionError("unreachable")  # pragma: no cover


def _error_code(response: httpx2.Response) -> str:
    """The `error.code` from store-api's error shape, or "?" if the body isn't one."""
    return _error_field(response, "code")


def _error_message(response: httpx2.Response) -> str:
    return _error_field(response, "message")


def _error_field(response: httpx2.Response, name: str) -> str:
    try:
        return str(response.json()["error"][name])
    except (ValueError, KeyError, TypeError):
        return "?"

"""StoreClient against a fake store-api (httpx2.MockTransport): every outcome the network
can produce becomes a result, OrderNotFound or StoreUnavailable. Plus secret references."""

import json
import logging
from pathlib import Path

import httpx2
import pytest

from support_agent.agents import store_client
from support_agent.agents.store_client import (
    OrderNotFound,
    SecretNotFound,
    StoreConflict,
    StoreUnavailable,
    resolve_secret,
)
from tests.fake_store import TOKEN, error, fake_store, store_handler

pytestmark = pytest.mark.anyio


async def test_reads_an_order_with_the_token() -> None:
    requests: list[httpx2.Request] = []
    async with fake_store(store_handler(requests)) as store:
        order = await store.get_order("ORD-10002")
    assert order["status"] == "shipped"
    (request,) = requests
    assert request.url == "http://store.test/orders/ORD-10002"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"


async def test_reads_shipments_and_payments() -> None:
    async with fake_store() as store:
        shipments = await store.get_shipments("ORD-10002")
        payments = await store.get_payments("ORD-10006")
    assert shipments["shipments"][0]["carrier"] == "Delhivery"
    assert payments["refundable_paise"] == 0


async def test_refund_sends_the_amount_reason_and_idempotency_key() -> None:
    requests: list[httpx2.Request] = []
    async with fake_store(store_handler(requests)) as store:
        result = await store.create_refund("ORD-10001", 50_000, "Damaged", "run-1:ORD-10001")
        everything = await store.create_refund("ORD-10001", None, "Lost", "run-2:ORD-10001")
    assert result["refundable_paise"] == 104_700
    assert everything["refund"]["amount_paise"] == 154_700
    first, second = requests
    assert (first.method, first.url.path) == ("POST", "/orders/ORD-10001/refunds")
    assert first.headers["Idempotency-Key"] == "run-1:ORD-10001"
    assert json.loads(first.content) == {"amount_paise": 50_000, "reason": "Damaged"}
    assert json.loads(second.content) == {"reason": "Lost"}  # no amount: all that's left


async def test_cancel_and_409_conflicts() -> None:
    async with fake_store() as store:
        cancelled = await store.cancel_order("ORD-10003")
        with pytest.raises(StoreConflict) as conflict:
            await store.cancel_order("ORD-10002")
    assert cancelled["status"] == "cancelled"
    assert (conflict.value.code, conflict.value.message) == ("cannot_cancel", "Already shipped")


async def test_404_is_order_not_found() -> None:
    async with fake_store() as store:
        with pytest.raises(OrderNotFound):
            await store.get_order("ORD-99999")


async def test_a_bad_token_is_unavailable_and_logged_as_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with fake_store(token="wrong-token") as store:
        with caplog.at_level(logging.ERROR), pytest.raises(StoreUnavailable, match="401"):
            await store.get_order("ORD-10002")
    assert "store-api rejected our token (invalid_token)" in caplog.text
    assert "wrong-token" not in caplog.text  # the token itself is never logged


@pytest.mark.parametrize(
    "response",
    [
        error(500, "internal_error", "Something went wrong"),
        httpx2.Response(502, text="<html>Bad gateway</html>"),  # a proxy, not store-api
        error(422, "invalid_request", "Bad"),
    ],
    ids=["500", "502-not-json", "422"],
)
async def test_other_answers_are_unavailable(
    response: httpx2.Response, caplog: pytest.LogCaptureFixture
) -> None:
    async with fake_store(lambda request: response) as store:
        with caplog.at_level(logging.WARNING), pytest.raises(StoreUnavailable):
            await store.get_order("ORD-10002")
    assert f"answered {response.status_code}" in caplog.text


async def test_a_slow_store_is_unavailable_without_a_retry() -> None:
    calls = 0

    def slow(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        raise httpx2.ReadTimeout("timed out", request=request)

    async with fake_store(slow) as store:
        with pytest.raises(StoreUnavailable, match="ReadTimeout"):
            await store.get_order("ORD-10002")
    assert calls == 1


async def test_a_failed_connection_is_retried_once() -> None:
    calls = 0
    answer = store_handler()

    def flaky(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx2.ConnectError("connection refused", request=request)
        return answer(request)

    async with fake_store(flaky) as store:
        order = await store.get_order("ORD-10002")
    assert (order["order_number"], calls) == ("ORD-10002", 2)


@pytest.mark.parametrize("exc", [httpx2.ConnectError, httpx2.ConnectTimeout])
async def test_a_store_that_stays_down_is_unavailable_after_two_tries(
    exc: type[httpx2.TransportError],
) -> None:
    calls = 0

    def down(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        raise exc("refused", request=request)

    async with fake_store(down) as store:
        with pytest.raises(StoreUnavailable, match="can't connect"):
            await store.get_order("ORD-10002")
    assert calls == 2


async def test_real_timeouts_are_set() -> None:
    assert store_client.TIMEOUT.connect == 3.0
    assert store_client.TIMEOUT.read == 10.0


async def test_the_connection_pool_is_closed_on_exit() -> None:
    async with fake_store() as store:
        pass
    assert store._http.is_closed


# --- Secret references ------------------------------------------------------------------


def test_secret_from_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(store_client, "REPO_ROOT_ENV", tmp_path / "missing.env")
    monkeypatch.setenv("SOME_TOKEN", "from-env")
    assert resolve_secret("SOME_TOKEN") == "from-env"


def test_secret_from_the_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SOME_TOKEN=from-file\n")
    monkeypatch.setattr(store_client, "REPO_ROOT_ENV", env_file)
    monkeypatch.delenv("SOME_TOKEN", raising=False)
    assert resolve_secret("SOME_TOKEN") == "from-file"


def test_a_missing_or_empty_secret_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("EMPTY_TOKEN=\n")
    monkeypatch.setattr(store_client, "REPO_ROOT_ENV", env_file)
    monkeypatch.delenv("SOME_TOKEN", raising=False)
    monkeypatch.delenv("EMPTY_TOKEN", raising=False)
    for ref in ("SOME_TOKEN", "EMPTY_TOKEN"):
        with pytest.raises(SecretNotFound, match=ref):
            resolve_secret(ref)


# --- The real store-api (opt-in: `uv run pytest -m store --no-cov`) ---------------------


@pytest.mark.store
async def test_live_store_answers_in_the_expected_shapes(
    live_store: store_client.StoreClient,
) -> None:
    order = await live_store.get_order("ORD-10002")
    shipments = await live_store.get_shipments("ORD-10002")
    payments = await live_store.get_payments("ORD-10006")
    # The fields the tools read, checked against the real contract (the fake copies it).
    assert {"order_number", "status", "customer_name", "items", "shipping_address",
            "total_paise", "placed_at"} <= set(order)  # fmt: skip
    assert {"carrier", "tracking_number", "status", "shipped_at", "estimated_delivery",
            "delivered_at"} <= set(shipments["shipments"][0])  # fmt: skip
    assert {"paid_paise", "refunded_paise", "refundable_paise", "payments"} <= set(payments)
    with pytest.raises(OrderNotFound):
        await live_store.get_order("ORD-99999")

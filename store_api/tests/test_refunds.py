"""POST /orders/{n}/refunds: amounts, business rules and idempotency."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response


def refund(
    client: TestClient, auth: dict[str, str], order: str, key: str, body: dict[str, Any]
) -> Response:
    return client.post(
        f"/orders/{order}/refunds", json=body, headers=auth | {"Idempotency-Key": key}
    )


def refund_rows(client: TestClient, auth: dict[str, str], order: str) -> list[dict[str, Any]]:
    body = client.get(f"/orders/{order}/payments", headers=auth).json()
    return [p for p in body["payments"] if p["kind"] == "refund"]


# --- Amounts and rules ----------------------------------------------------------


def test_partial_refund(client: TestClient, auth: dict[str, str]) -> None:
    r = refund(
        client, auth, "ORD-10008", "key-partial-1", {"amount_paise": 54900, "reason": "Dent"}
    )
    assert r.status_code == 201
    body = r.json()
    assert body["refund"]["amount_paise"] == 54900
    assert body["refund"]["reason"] == "Dent"
    assert body["refund"]["reference"].startswith("rfnd_")
    assert body["refundable_paise"] == 124800 - 54900
    assert "Idempotent-Replayed" not in r.headers


def test_no_amount_refunds_everything_left(client: TestClient, auth: dict[str, str]) -> None:
    # ORD-10007: 2,298 paid, 799 already refunded -> 1,499 left
    r = refund(client, auth, "ORD-10007", "key-rest-0001", {"reason": "Speaker faulty too"})
    assert r.status_code == 201
    assert r.json()["refund"]["amount_paise"] == 149900
    assert r.json()["refundable_paise"] == 0


def test_refund_goes_back_to_the_original_method(client: TestClient, auth: dict[str, str]) -> None:
    r = refund(client, auth, "ORD-10002", "key-method-01", {"reason": "Late"})  # paid by card
    assert r.json()["refund"]["method"] == "card"


def test_cannot_refund_more_than_is_left(client: TestClient, auth: dict[str, str]) -> None:
    r = refund(client, auth, "ORD-10007", "key-toomuch-1", {"amount_paise": 149901, "reason": "x"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "exceeds_refundable"
    assert len(refund_rows(client, auth, "ORD-10007")) == 1  # only the seed refund


def test_exactly_what_is_left_is_allowed(client: TestClient, auth: dict[str, str]) -> None:
    r = refund(client, auth, "ORD-10007", "key-exact-001", {"amount_paise": 149900, "reason": "x"})
    assert r.status_code == 201


@pytest.mark.parametrize("order", ["ORD-10006", "ORD-10005"])  # already fully refunded
def test_nothing_left_to_refund(client: TestClient, auth: dict[str, str], order: str) -> None:
    r = refund(client, auth, order, "key-nothing-1", {"reason": "x"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "nothing_to_refund"


@pytest.mark.parametrize("order", ["ORD-10010", "ORD-10012"])  # card declined, unpaid COD
def test_cannot_refund_an_unpaid_order(
    client: TestClient, auth: dict[str, str], order: str
) -> None:
    r = refund(client, auth, order, "key-unpaid-01", {"reason": "x"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "nothing_to_refund"


def test_unknown_order_is_404(client: TestClient, auth: dict[str, str]) -> None:
    assert refund(client, auth, "ORD-99999", "key-unknown-1", {"reason": "x"}).status_code == 404


# --- Malformed requests ---------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"amount_paise": 0, "reason": "x"}, "amount_paise"),
        ({"amount_paise": -100, "reason": "x"}, "amount_paise"),
        ({"amount_paise": 100}, "reason"),
        ({"amount_paise": 100, "reason": "  "}, "reason"),
    ],
)
def test_invalid_refund_body(
    client: TestClient, auth: dict[str, str], body: dict[str, Any], field: str
) -> None:
    r = refund(client, auth, "ORD-10008", "key-invalid-1", body)
    assert r.status_code == 422
    assert r.json()["error"]["details"][0]["field"] == field


def test_idempotency_key_is_required(client: TestClient, auth: dict[str, str]) -> None:
    r = client.post("/orders/ORD-10008/refunds", json={"reason": "x"}, headers=auth)
    assert r.status_code == 422
    assert r.json()["error"]["details"][0]["field"] == "Idempotency-Key"


def test_idempotency_key_too_short(client: TestClient, auth: dict[str, str]) -> None:
    assert refund(client, auth, "ORD-10008", "short", {"reason": "x"}).status_code == 422


# --- Idempotency ----------------------------------------------------------------


def test_retry_returns_the_original_refund(client: TestClient, auth: dict[str, str]) -> None:
    body = {"amount_paise": 54900, "reason": "Dent"}
    first = refund(client, auth, "ORD-10008", "key-retry-001", body)
    second = refund(client, auth, "ORD-10008", "key-retry-001", body)

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json()["refund"] == first.json()["refund"]
    assert len(refund_rows(client, auth, "ORD-10008")) == 1  # money moved once


@pytest.mark.parametrize(
    ("order", "body"),
    [
        ("ORD-10008", {"amount_paise": 10000, "reason": "Dent"}),  # different amount
        ("ORD-10008", {"amount_paise": 54900, "reason": "Other"}),  # different reason
        ("ORD-10001", {"amount_paise": 54900, "reason": "Dent"}),  # different order
    ],
)
def test_same_key_with_a_different_request_is_refused(
    client: TestClient, auth: dict[str, str], order: str, body: dict[str, Any]
) -> None:
    refund(client, auth, "ORD-10008", "key-reuse-001", {"amount_paise": 54900, "reason": "Dent"})
    r = refund(client, auth, order, "key-reuse-001", body)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "idempotency_key_reused"


def test_everything_left_and_an_explicit_amount_are_different_requests(
    client: TestClient, auth: dict[str, str]
) -> None:
    # Both would be 1,248 on ORD-10008, but one means "whatever is left": not the same request.
    refund(client, auth, "ORD-10008", "key-allleft-1", {"reason": "Dent"})
    r = refund(
        client, auth, "ORD-10008", "key-allleft-1", {"amount_paise": 124800, "reason": "Dent"}
    )
    assert r.json()["error"]["code"] == "idempotency_key_reused"


def test_replay_works_even_after_the_order_is_fully_refunded(
    client: TestClient, auth: dict[str, str]
) -> None:
    # The key check comes before the "anything left?" check, so a late retry still
    # gets its refund back instead of a confusing "nothing to refund".
    first = refund(client, auth, "ORD-10008", "key-late-0001", {"reason": "All of it"})
    late_retry = refund(client, auth, "ORD-10008", "key-late-0001", {"reason": "All of it"})
    assert late_retry.status_code == 200
    assert late_retry.json()["refund"] == first.json()["refund"]

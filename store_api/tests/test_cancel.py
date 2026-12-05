"""POST /orders/{n}/cancel: only before shipping; anything paid is refunded."""

from typing import Any

import pytest
from fastapi.testclient import TestClient


def payments(client: TestClient, auth: dict[str, str], order: str) -> Any:
    return client.get(f"/orders/{order}/payments", headers=auth).json()


def test_cancel_paid_order_refunds_in_full(client: TestClient, auth: dict[str, str]) -> None:
    r = client.post("/orders/ORD-10003/cancel", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "cancelled"
    refund = body["refund"]
    assert refund["kind"] == "refund"
    assert refund["amount_paise"] == 249900
    assert refund["method"] == "upi"  # back the way it was paid
    assert refund["reason"] == "Order cancelled"
    assert payments(client, auth, "ORD-10003")["refundable_paise"] == 0


def test_cancel_twice_returns_the_same_refund(client: TestClient, auth: dict[str, str]) -> None:
    first = client.post("/orders/ORD-10003/cancel", headers=auth).json()
    second = client.post("/orders/ORD-10003/cancel", headers=auth)
    assert second.status_code == 200
    assert second.json()["refund"]["reference"] == first["refund"]["reference"]
    refunds = [p for p in payments(client, auth, "ORD-10003")["payments"] if p["kind"] == "refund"]
    assert len(refunds) == 1


def test_cancel_unpaid_cash_on_delivery(client: TestClient, auth: dict[str, str]) -> None:
    r = client.post("/orders/ORD-10012/cancel", headers=auth)
    assert r.status_code == 200
    assert r.json()["refund"] is None
    # The cash will never be collected now
    assert [p["status"] for p in payments(client, auth, "ORD-10012")["payments"]] == ["failed"]


def test_cancel_order_whose_payment_failed(client: TestClient, auth: dict[str, str]) -> None:
    r = client.post("/orders/ORD-10010/cancel", headers=auth)
    assert r.status_code == 200
    assert r.json() == {"order_number": "ORD-10010", "status": "cancelled", "refund": None}


def test_cancel_already_cancelled_order_changes_nothing(
    client: TestClient, auth: dict[str, str]
) -> None:
    before = payments(client, auth, "ORD-10005")
    r = client.post("/orders/ORD-10005/cancel", headers=auth)
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled"
    assert payments(client, auth, "ORD-10005") == before


@pytest.mark.parametrize(
    ("order", "status"),
    [
        ("ORD-10002", "shipped"),
        ("ORD-10004", "shipped"),
        ("ORD-10001", "delivered"),
        ("ORD-10008", "delivered"),
    ],
)
def test_cannot_cancel_after_shipping(
    client: TestClient, auth: dict[str, str], order: str, status: str
) -> None:
    r = client.post(f"/orders/{order}/cancel", headers=auth)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "cannot_cancel"
    assert client.get(f"/orders/{order}", headers=auth).json()["status"] == status


def test_unknown_order_is_404(client: TestClient, auth: dict[str, str]) -> None:
    assert client.post("/orders/ORD-99999/cancel", headers=auth).status_code == 404

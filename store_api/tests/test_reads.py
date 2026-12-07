"""Read endpoints: orders, shipments, payments."""

import pytest
from fastapi.testclient import TestClient


def test_orders_by_email_newest_first(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/orders", params={"email": "riya.sharma@example.com"}, headers=auth)
    assert r.status_code == 200
    assert [o["order_number"] for o in r.json()] == ["ORD-10012", "ORD-10002", "ORD-10001"]


def test_orders_by_email_ignores_case_and_spaces(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/orders", params={"email": "  Riya.Sharma@EXAMPLE.com "}, headers=auth)
    assert len(r.json()) == 3


def test_order_summary_fields(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/orders", params={"email": "riya.sharma@example.com"}, headers=auth)
    first_order = r.json()[-1]  # ORD-10001: 2 bottles + 1 mug set
    assert first_order == {
        "order_number": "ORD-10001",
        "status": "delivered",
        "total_paise": 154700,
        "currency": "INR",
        "placed_at": "2026-01-03T12:00:00Z",
        "item_count": 3,
    }


def test_unknown_email_gives_an_empty_list_not_404(
    client: TestClient, auth: dict[str, str]
) -> None:
    r = client.get("/orders", params={"email": "nobody@example.com"}, headers=auth)
    assert r.status_code == 200
    assert r.json() == []


def test_orders_without_email_is_invalid(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/orders", headers=auth)
    assert r.status_code == 422
    error = r.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["details"] == [{"field": "email", "problem": "Field required"}]


def test_order_detail(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/orders/ORD-10007", headers=auth)
    assert r.status_code == 200
    order = r.json()
    assert order["status"] == "delivered"
    assert order["customer_email"] == "meera.iyer@example.com"
    assert order["items"] == [
        {"sku": "SPKR-MINI-01", "name": "Bluetooth Speaker Mini", "quantity": 1,
         "unit_price_paise": 149900},
        {"sku": "CHRG-30W-01", "name": "USB-C Fast Charger 30W", "quantity": 1,
         "unit_price_paise": 79900},
    ]  # fmt: skip
    assert order["total_paise"] == 229800
    assert order["shipping_address"]["city"] == "Chennai"
    assert order["shipping_address"]["postal_code"] == "600018"


def test_internal_ids_never_leave_the_service(client: TestClient, auth: dict[str, str]) -> None:
    body = client.get("/orders/ORD-10007", headers=auth).text
    for internal in ('"id"', "customer_id", "order_id", "product_id", "idempotency_key"):
        assert internal not in body


def test_order_number_is_case_insensitive(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/orders/ord-10007", headers=auth)
    assert r.json()["order_number"] == "ORD-10007"


@pytest.mark.parametrize(
    "path", ["/orders/ORD-99999", "/orders/ORD-99999/shipments", "/orders/ORD-99999/payments"]
)
def test_unknown_order_is_404(client: TestClient, auth: dict[str, str], path: str) -> None:
    r = client.get(path, headers=auth)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "order_not_found"


def test_shipment_in_transit(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/orders/ORD-10002/shipments", headers=auth)
    body = r.json()
    assert body["order_status"] == "shipped"
    [shipment] = body["shipments"]
    assert shipment["status"] == "in_transit"
    assert shipment["estimated_delivery"] == "2026-01-16"  # FIXED_NOW + 1 day
    assert shipment["delivered_at"] is None


@pytest.mark.parametrize(
    ("order_number", "status"),
    [("ORD-10004", "out_for_delivery"), ("ORD-10008", "damaged"), ("ORD-10009", "lost")],
)
def test_shipment_statuses(
    client: TestClient, auth: dict[str, str], order_number: str, status: str
) -> None:
    r = client.get(f"/orders/{order_number}/shipments", headers=auth)
    assert r.json()["shipments"][0]["status"] == status


def test_order_not_shipped_has_no_shipments(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/orders/ORD-10003/shipments", headers=auth)
    assert r.json()["shipments"] == []


def test_payments_with_partial_refund(client: TestClient, auth: dict[str, str]) -> None:
    body = client.get("/orders/ORD-10007/payments", headers=auth).json()
    assert body["paid_paise"] == 229800
    assert body["refunded_paise"] == 79900
    assert body["refundable_paise"] == 149900
    assert [(p["kind"], p["amount_paise"]) for p in body["payments"]] == [
        ("charge", 229800),
        ("refund", 79900),
    ]


def test_failed_charge_counts_as_nothing_paid(client: TestClient, auth: dict[str, str]) -> None:
    body = client.get("/orders/ORD-10010/payments", headers=auth).json()
    assert body["payments"][0]["status"] == "failed"
    assert body["paid_paise"] == 0
    assert body["refundable_paise"] == 0


def test_products_are_the_active_ones_by_name(client: TestClient, auth: dict[str, str]) -> None:
    r = client.get("/products", headers=auth)
    assert r.status_code == 200
    products = r.json()
    names = [p["name"] for p in products]
    assert names == sorted(names)
    assert len(products) == 14  # 15 in the seed, one withdrawn
    assert {
        "sku": "HEAD-OE-01",
        "name": "Wireless Over-Ear Headphones",
        "price_paise": 499900,
        "currency": "INR",
    } in products


def test_products_need_the_token(client: TestClient) -> None:
    assert client.get("/products").status_code == 401

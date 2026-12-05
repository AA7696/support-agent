"""PUT /orders/{n}/shipping-address: only before the order ships."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

NEW_ADDRESS = {
    "name": "Arjun Mehta",
    "line1": "7 Hill Road",
    "line2": "2nd floor",
    "city": "Mumbai",
    "state": "Maharashtra",
    "postal_code": "400050",
}


def put_address(
    client: TestClient, auth: dict[str, str], order: str, body: dict[str, Any]
) -> Response:
    return client.put(f"/orders/{order}/shipping-address", json=body, headers=auth)


@pytest.mark.parametrize("order", ["ORD-10003", "ORD-10010"])  # processing, pending_payment
def test_address_changes_before_shipping(
    client: TestClient, auth: dict[str, str], order: str
) -> None:
    r = put_address(client, auth, order, NEW_ADDRESS)
    assert r.status_code == 200
    assert r.json()["shipping_address"] == NEW_ADDRESS
    # And it was saved, not just echoed back
    saved = client.get(f"/orders/{order}", headers=auth).json()["shipping_address"]
    assert saved == NEW_ADDRESS


def test_same_address_twice_is_harmless(client: TestClient, auth: dict[str, str]) -> None:
    first = put_address(client, auth, "ORD-10003", NEW_ADDRESS)
    second = put_address(client, auth, "ORD-10003", NEW_ADDRESS)
    assert first.status_code == second.status_code == 200
    assert first.json()["shipping_address"] == second.json()["shipping_address"]


def test_line2_is_optional(client: TestClient, auth: dict[str, str]) -> None:
    body = {k: v for k, v in NEW_ADDRESS.items() if k != "line2"}
    r = put_address(client, auth, "ORD-10003", body)
    assert r.status_code == 200
    assert r.json()["shipping_address"]["line2"] is None


@pytest.mark.parametrize(
    "order",
    ["ORD-10002", "ORD-10004", "ORD-10001", "ORD-10005"],  # in transit, out for delivery,
)  # delivered, cancelled
def test_address_is_locked_once_shipped_or_cancelled(
    client: TestClient, auth: dict[str, str], order: str
) -> None:
    before = client.get(f"/orders/{order}", headers=auth).json()["shipping_address"]
    r = put_address(client, auth, order, NEW_ADDRESS)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "address_locked"
    after = client.get(f"/orders/{order}", headers=auth).json()["shipping_address"]
    assert after == before


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"postal_code": "04005"}, "postal_code"),  # too short
        ({"postal_code": "1234567"}, "postal_code"),  # too long
        ({"postal_code": "012345"}, "postal_code"),  # can't start with 0
        ({"postal_code": "abcdef"}, "postal_code"),
        ({"name": "   "}, "name"),  # only spaces
        ({"line1": "x" * 201}, "line1"),  # longer than the column
    ],
)
def test_invalid_address_is_rejected(
    client: TestClient, auth: dict[str, str], change: dict[str, str], field: str
) -> None:
    r = put_address(client, auth, "ORD-10003", NEW_ADDRESS | change)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_request"
    assert [d["field"] for d in r.json()["error"]["details"]] == [field]


def test_missing_field_is_rejected(client: TestClient, auth: dict[str, str]) -> None:
    body = {k: v for k, v in NEW_ADDRESS.items() if k != "city"}
    r = put_address(client, auth, "ORD-10003", body)
    assert r.status_code == 422
    assert r.json()["error"]["details"][0]["field"] == "city"


def test_unknown_order_is_404(client: TestClient, auth: dict[str, str]) -> None:
    assert put_address(client, auth, "ORD-99999", NEW_ADDRESS).status_code == 404

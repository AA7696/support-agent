"""A fake store-api for offline tests: a few story orders in store-api's JSON shapes
(D-023), served through httpx2.MockTransport. No network, no store process.

The live tests (`-m store`, `-m live`) check the real store-api answers in these shapes.
"""

import re
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import httpx2

from support_agent.agents.store_client import StoreClient
from support_agent.agents.store_tools import make_tools
from support_agent.agents.tools import Tool

TODAY = date(2026, 12, 6)
TOKEN = "test-store-token"
BASE_URL = "http://store.test"

Handler = Callable[[httpx2.Request], httpx2.Response]


def at(offset_days: int, hour: int = 6) -> str:
    """A store-api timestamp (UTC) `offset_days` from TODAY. 06:00 UTC is 11:30 in India,
    so the Indian calendar day is the same."""
    return f"{(TODAY + timedelta(days=offset_days)).isoformat()}T{hour:02d}:00:00+00:00"


def on(offset_days: int) -> str:
    return (TODAY + timedelta(days=offset_days)).isoformat()


def _order(
    number: str,
    status: str,
    placed: int,
    items: list[tuple[str, int, int]],
    *,
    customer: str = "Riya Sharma",
    city: str = "Pune",
) -> dict[str, Any]:
    return {
        "order_number": number,
        "status": status,
        "customer_name": customer,
        "customer_email": "riya@example.com",
        "items": [
            {"sku": f"SKU-{i}", "name": name, "quantity": qty, "unit_price_paise": price}
            for i, (name, qty, price) in enumerate(items)
        ],
        "shipping_address": {
            "name": customer,
            "line1": "12 MG Road",
            "line2": None,
            "city": city,
            "state": "Maharashtra",
            "postal_code": "411001",
        },
        "total_paise": sum(qty * price for _, qty, price in items),
        "currency": "INR",
        "placed_at": at(placed),
        "updated_at": at(placed),
    }


def _shipment(
    carrier: str, status: str, shipped: int, est: int, delivered: int | None
) -> dict[str, Any]:
    return {
        "carrier": carrier,
        "tracking_number": f"{carrier[:2].upper()}123456",
        "status": status,
        "shipped_at": at(shipped),
        "estimated_delivery": on(est),
        "delivered_at": None if delivered is None else at(delivered),
    }


def _payment(
    ref: str, kind: str, amount: int, days: int, reason: str | None = None
) -> dict[str, Any]:
    return {
        "reference": ref,
        "kind": kind,
        "status": "succeeded",
        "method": "upi",
        "amount_paise": amount,
        "reason": reason,
        "created_at": at(days),
    }


def story_orders() -> dict[str, dict[str, Any]]:
    """Order number -> {"order", "shipments", "payments"} as store-api would return them."""
    orders = {
        "ORD-10001": (
            _order(
                "ORD-10001",
                "delivered",
                -12,
                [("Stainless Steel Water Bottle 1L", 2, 54900), ("Ceramic Coffee Mug", 1, 44900)],
            ),
            [_shipment("BlueDart", "delivered", -11, -8, -8)],
            [_payment("PAY-1", "charge", 154700, -12)],
        ),
        "ORD-10002": (
            _order("ORD-10002", "shipped", -3, [("LED Desk Lamp", 1, 119900)]),
            [_shipment("Delhivery", "in_transit", -2, 1, None)],
            [_payment("PAY-2", "charge", 119900, -3)],
        ),
        "ORD-10003": (
            _order("ORD-10003", "processing", -1, [("Running Shoes", 1, 349950)]),
            [],
            [_payment("PAY-3", "charge", 349950, -1)],
        ),
        "ORD-10006": (
            _order("ORD-10006", "delivered", -25, [("Cotton Kurta", 1, 99900)]),
            [_shipment("BlueDart", "delivered", -24, -21, -21)],
            [
                _payment("PAY-6", "charge", 99900, -25),
                _payment("REF-6", "refund", 99900, -15, "Returned: wrong size"),
            ],
        ),
        "ORD-10009": (
            _order("ORD-10009", "shipped", -14, [("Smart Fitness Band", 1, 299900)]),
            [_shipment("India Post", "lost", -13, -7, None)],
            [_payment("PAY-9", "charge", 299900, -14)],
        ),
    }
    result = {}
    for number, (order, shipments, payments) in orders.items():
        paid = sum(p["amount_paise"] for p in payments if p["kind"] == "charge")
        refunded = sum(p["amount_paise"] for p in payments if p["kind"] == "refund")
        result[number] = {
            "order": order,
            "shipments": {
                "order_number": number,
                "order_status": order["status"],
                "shipments": shipments,
            },
            "payments": {
                "order_number": number,
                "currency": "INR",
                "paid_paise": paid,
                "refunded_paise": refunded,
                "refundable_paise": paid - refunded,
                "payments": payments,
            },
        }
    return result


def error(status: int, code: str, message: str) -> httpx2.Response:
    return httpx2.Response(status, json={"error": {"code": code, "message": message}})


def store_handler(requests: list[httpx2.Request] | None = None) -> Handler:
    """Answers like store-api: bearer token, the three read endpoints, 404 for unknown
    orders. Every request is recorded in `requests` if given."""
    data = story_orders()

    def handle(request: httpx2.Request) -> httpx2.Response:
        if requests is not None:
            requests.append(request)
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return error(401, "invalid_token", "Missing or invalid service token")
        match = re.fullmatch(r"/orders/([^/]+)(?:/(shipments|payments))?", request.url.path)
        if request.method != "GET" or match is None:
            return error(404, "not_found", "Not found")
        number, part = match.group(1).upper(), match.group(2) or "order"
        if number not in data:
            return error(404, "order_not_found", f"No order {number!r}")
        return httpx2.Response(200, json=data[number][part])

    return handle


def fake_store(handler: Handler | None = None, token: str = TOKEN) -> StoreClient:
    return StoreClient(BASE_URL, token, transport=httpx2.MockTransport(handler or store_handler()))


def fake_tools(handler: Handler | None = None) -> dict[str, Tool]:
    """The real tools, reading from the fake store."""
    return make_tools(fake_store(handler))

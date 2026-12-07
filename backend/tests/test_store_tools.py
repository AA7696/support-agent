"""The store tools: store-api's replies reshaped for a model (rupees, Indian dates, no
email or street address), not-found as a normal result, an unavailable store as a failed
run with a safe message."""

import json
from typing import Any

import httpx2
import pytest

from support_agent.agents import store_tools
from support_agent.agents.hand_loop import ToolRequest, run_tool
from support_agent.agents.store_client import StoreClient
from support_agent.agents.store_tools import STORE_UNAVAILABLE_MESSAGE, day, make_tools
from support_agent.agents.tools import Tool, rupees
from tests.fake_store import fake_policy, fake_tools, on

pytestmark = pytest.mark.anyio


async def call(
    name: str, order_number: str, tools: dict[str, Tool] | None = None
) -> tuple[dict[str, Any], bool]:
    request = ToolRequest("call_1", name, json.dumps({"order_number": order_number}))
    tool_run = await run_tool(
        tools or fake_tools(), request, agent="assistant", policy=fake_policy()
    )
    return json.loads(tool_run.output), tool_run.ok


async def test_lookup_order() -> None:
    order, ok = await call("lookup_order", " ord-10001 ")  # spaces and lower case are fine
    assert ok
    assert order == {
        "order_number": "ORD-10001",
        "status": "delivered",
        "placed_on": on(-12),
        "customer_name": "Riya Sharma",
        "ships_to_city": "Pune",
        "items": [
            {"name": "Stainless Steel Water Bottle 1L", "quantity": 2, "price": "₹549"},
            {"name": "Ceramic Coffee Mug", "quantity": 1, "price": "₹449"},
        ],
        "total": "₹1,547",
    }


async def test_lookup_order_leaves_out_contact_details() -> None:
    order, _ = await call("lookup_order", "ORD-10001")
    text = json.dumps(order)
    assert "riya@example.com" not in text
    assert "12 MG Road" not in text
    assert "411001" not in text


async def test_track_shipment() -> None:
    tracking, ok = await call("track_shipment", "ORD-10009")
    assert ok
    assert tracking == {
        "order_number": "ORD-10009",
        "order_status": "shipped",
        "shipments": [
            {
                "carrier": "India Post",
                "tracking_number": "IN123456",
                "status": "lost",
                "shipped_on": on(-13),
                "estimated_delivery": on(-7),
                "delivered_on": None,
            }
        ],
    }


async def test_track_shipment_before_shipping() -> None:
    tracking, _ = await call("track_shipment", "ORD-10003")
    assert tracking["shipments"] == "Not shipped yet"


async def test_get_payments() -> None:
    payments, ok = await call("get_payments", "ORD-10006")
    assert ok
    assert payments["paid"] == "₹999"
    assert payments["refunded"] == "₹999"
    assert payments["still_refundable"] == "₹0"
    assert payments["payments"][1] == {
        "reference": "REF-6",
        "kind": "refund",
        "status": "succeeded",
        "method": "upi",
        "amount": "₹999",
        "reason": "Returned: wrong size",
        "on": on(-15),
    }


@pytest.mark.parametrize("name", ["lookup_order", "track_shipment", "get_payments"])
async def test_unknown_order_is_a_normal_result(name: str) -> None:
    result, ok = await call(name, "ORD-99999")
    assert ok
    assert result == {"error": "order_not_found", "message": "No order ORD-99999"}


@pytest.mark.parametrize("name", ["lookup_order", "track_shipment", "get_payments"])
async def test_unavailable_store_is_a_failed_run_with_a_safe_message(name: str) -> None:
    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused to 10.0.0.5", request=request)

    result, ok = await call(name, "ORD-10002", fake_tools(down))
    assert not ok
    assert result == {"error": "store_unavailable", "message": STORE_UNAVAILABLE_MESSAGE}
    assert "10.0.0.5" not in json.dumps(result)  # no internal details for the model


async def test_a_bad_order_number_never_reaches_the_store() -> None:
    requests: list[httpx2.Request] = []

    def record(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json={})

    result, ok = await call("lookup_order", "ORD-1/../../admin", fake_tools(record))
    assert (ok, result["error"]) == (False, "invalid_arguments")
    assert requests == []


def test_rupees() -> None:
    assert rupees(119900) == "₹1,199"
    assert rupees(54950) == "₹549.50"
    assert rupees(5) == "₹0.05"
    assert rupees(0) == "₹0"


def test_dates_are_indian_calendar_days() -> None:
    # 20:00 UTC on 3 December is 01:30 on 4 December in India.
    assert day("2026-12-03T20:00:00+00:00") == "2026-12-04"
    assert day("2026-12-03T06:00:00Z") == "2026-12-03"
    assert day(None) is None


def test_tool_names_and_order() -> None:
    store = StoreClient("http://unused", "t")
    assert list(make_tools(store)) == [
        "lookup_order", "track_shipment", "get_payments", "search_policy",
        "cancel_order", "issue_refund",
    ]  # fmt: skip
    assert store_tools.GET_PAYMENTS_SCHEMA["description"].endswith("It can't issue refunds.")


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("cannot_cancel", "already shipped"),
        ("idempotency_key_reused", "already made in this conversation"),
        ("something_new", "The store refused this"),
    ],
)
async def test_a_refused_action_is_explained_in_our_own_words(code: str, text: str) -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(409, json={"error": {"code": code, "message": "internal words"}})

    tools = make_tools(StoreClient("http://s", "t", transport=httpx2.MockTransport(refuse)))
    result = await tools["cancel_order"].run(store_tools.OrderNumberArgs(order_number="ORD-1"))
    assert result["error"] == code
    assert text in result["message"]
    assert "internal words" not in result["message"]

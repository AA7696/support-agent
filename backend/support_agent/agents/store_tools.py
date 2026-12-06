"""The agent's tools over the real store (Step 3.3): look up an order, track it, see its
payments, read a policy. Read-only on purpose: refunds and other actions wait for the
policy engine and human approval (Phase 6), because store-api executes whatever an
authenticated caller asks (D-023).

Each tool reshapes store-api's reply for a model:
- amounts as "₹1,199", not paise to divide;
- dates as Indian calendar days (the store is in India), not UTC timestamps;
- only what the conversation needs: no customer email or street address.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from pydantic import BaseModel, StringConstraints

from support_agent.agents.store_client import OrderNotFound, StoreClient, StoreUnavailable
from support_agent.agents.tools import SEARCH_POLICY, Tool, ToolFailed, rupees

# India has one time zone and no daylight saving, so a fixed offset is exact (and avoids
# needing the tzdata package on Windows).
IST = timezone(timedelta(hours=5, minutes=30), "IST")

STORE_UNAVAILABLE_MESSAGE = (
    "The order system isn't answering right now. Don't guess: tell the customer you "
    "couldn't check just now and that a colleague will follow up."
)

# --- Arguments ---------------------------------------------------------------------------

# The order number ends up in a URL path, so only letters, digits and dashes get through:
# nothing like "../" or "?" can reach store-api. It's the model's input, so it's untrusted.
OrderNumber = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9-]{1,20}$")
]


class OrderNumberArgs(BaseModel):
    order_number: OrderNumber


def order_number_schema(name: str, description: str) -> dict[str, Any]:
    """A strict schema for a tool whose only argument is an order number."""
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {
                "order_number": {
                    "type": "string",
                    "description": "The order number, e.g. ORD-10042",
                }
            },
            "required": ["order_number"],
            "additionalProperties": False,
        },
        "strict": True,
    }


LOOKUP_ORDER_SCHEMA = order_number_schema(
    "lookup_order",
    "Look up one order by its order number: status, items, total, when it was placed and "
    "the city it ships to. Use it whenever the customer asks about a specific order.",
)
TRACK_SHIPMENT_SCHEMA = order_number_schema(
    "track_shipment",
    "Where an order's parcel is: carrier, tracking number, status (in transit, out for "
    "delivery, delivered, damaged, lost) and the estimated or actual delivery date. Use it "
    "for 'where is my order' and 'when will it arrive' questions.",
)
GET_PAYMENTS_SCHEMA = order_number_schema(
    "get_payments",
    "An order's payments: what was paid and how, refunds already made, and how much could "
    "still be refunded. Use it for billing and refund questions. It can't issue refunds.",
)

# --- Reshaping store-api's replies -------------------------------------------------------


def day(timestamp: str | None) -> str | None:
    """An ISO timestamp from store-api (UTC) -> the calendar day in India."""
    if timestamp is None:
        return None
    return datetime.fromisoformat(timestamp).astimezone(IST).date().isoformat()


def shape_order(order: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_number": order["order_number"],
        "status": order["status"],
        "placed_on": day(order["placed_at"]),
        "customer_name": order["customer_name"],
        "ships_to_city": order["shipping_address"]["city"],
        "items": [
            {
                "name": item["name"],
                "quantity": item["quantity"],
                "price": rupees(item["unit_price_paise"]),
            }
            for item in order["items"]
        ],
        "total": rupees(order["total_paise"]),
    }


def shape_shipments(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_number": data["order_number"],
        "order_status": data["order_status"],
        # Empty until the order is packed: say so instead of an empty list to puzzle over.
        "shipments": [
            {
                "carrier": s["carrier"],
                "tracking_number": s["tracking_number"],
                "status": s["status"],
                "shipped_on": day(s["shipped_at"]),
                "estimated_delivery": s["estimated_delivery"],  # already a plain date
                "delivered_on": day(s["delivered_at"]),
            }
            for s in data["shipments"]
        ]
        or "Not shipped yet",
    }


def shape_payments(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_number": data["order_number"],
        "paid": rupees(data["paid_paise"]),
        "refunded": rupees(data["refunded_paise"]),
        "still_refundable": rupees(data["refundable_paise"]),
        "payments": [
            {
                "reference": p["reference"],
                "kind": p["kind"],
                "status": p["status"],
                "method": p["method"],
                "amount": rupees(p["amount_paise"]),
                "reason": p["reason"],
                "on": day(p["created_at"]),
            }
            for p in data["payments"]
        ],
    }


# --- The tools ---------------------------------------------------------------------------


def make_tools(store: StoreClient) -> dict[str, Tool]:
    """The agent's tools by name, reading from this store."""

    async def lookup_order(args: OrderNumberArgs) -> dict[str, Any]:
        number = args.order_number.upper()
        return await _ask_store(number, lambda: store.get_order(number), shape_order)

    async def track_shipment(args: OrderNumberArgs) -> dict[str, Any]:
        number = args.order_number.upper()
        return await _ask_store(number, lambda: store.get_shipments(number), shape_shipments)

    async def get_payments(args: OrderNumberArgs) -> dict[str, Any]:
        number = args.order_number.upper()
        return await _ask_store(number, lambda: store.get_payments(number), shape_payments)

    tools = [
        Tool(LOOKUP_ORDER_SCHEMA, OrderNumberArgs, lookup_order),
        Tool(TRACK_SHIPMENT_SCHEMA, OrderNumberArgs, track_shipment),
        Tool(GET_PAYMENTS_SCHEMA, OrderNumberArgs, get_payments),
        SEARCH_POLICY,
    ]
    return {t.name: t for t in tools}


async def _ask_store(
    number: str,
    fetch: Callable[[], Awaitable[dict[str, Any]]],
    shape: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Call store-api and reshape the reply. A missing order is a normal result the model
    reads; an unavailable store is a failed tool run with a safe message."""
    try:
        data = await fetch()
    except OrderNotFound:
        return {"error": "order_not_found", "message": f"No order {number}"}
    except StoreUnavailable as exc:
        raise ToolFailed("store_unavailable", STORE_UNAVAILABLE_MESSAGE) from exc
    return shape(data)

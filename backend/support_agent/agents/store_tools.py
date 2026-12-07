"""The agent's tools over the real store (Step 3.3): look up an order, track it, see its
payments, read a policy; and since Step 6.1 two actions, cancel an order and issue a
refund. store-api executes whatever an authenticated caller asks (D-023), so the actions
are safe only because hand_loop.run_tool() asks the policy engine (policy.py) first.

Each tool reshapes store-api's reply for a model:
- amounts as "₹1,199", not paise to divide;
- dates as Indian calendar days (the store is in India), not UTC timestamps;
- only what the conversation needs: no customer email or street address.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints, computed_field

from support_agent.agents.store_client import (
    OrderNotFound,
    StoreClient,
    StoreConflict,
    StoreUnavailable,
)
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


class RefundArgs(BaseModel):
    order_number: OrderNumber
    # Rupees, as the model reads them everywhere; None refunds all that's still refundable.
    amount_rupees: Annotated[Decimal, Field(gt=0, max_digits=10, decimal_places=2)] | None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def amount_paise(self) -> int | None:
        """What the store and the policy work in. Code converts; the model never does."""
        return None if self.amount_rupees is None else int(self.amount_rupees * 100)


def order_not_found(number: str) -> dict[str, Any]:
    """What the model reads for an order that doesn't exist. Also, word for word, for
    another customer's order (Step 6.3): the two must look the same."""
    return {"error": "order_not_found", "message": f"No order {number}"}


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

CANCEL_ORDER_SCHEMA = order_number_schema(
    "cancel_order",
    "Cancel an order that hasn't shipped yet. Anything paid is refunded in full "
    "automatically. Use it only when the customer clearly asked to cancel this order.",
)
ISSUE_REFUND_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": "issue_refund",
    "description": (
        "Refund money for an order back to the original payment method. Use it only when "
        "the customer asked for a refund and your manager told you to issue it. The store's "
        "rules are checked first: the result may say it was refused or that it needs a "
        "colleague's approval, in which case nothing was refunded."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "order_number": {"type": "string", "description": "The order number, e.g. ORD-10042"},
            "amount_rupees": {
                "type": ["number", "null"],
                "description": "How much to refund in rupees, e.g. 549.5; null to refund "
                "everything still refundable",
            },
            "reason": {"type": "string", "description": "Why, in a few words"},
        },
        "required": ["order_number", "amount_rupees", "reason"],
        "additionalProperties": False,
    },
    "strict": True,
}

# What the model reads when the store refuses an action. Our own words, not the store's.
CONFLICT_MESSAGES = {
    "cannot_cancel": "The order has already shipped, so it can't be cancelled.",
    "exceeds_refundable": "That is more than what can still be refunded.",
    "nothing_to_refund": "Nothing is left to refund on this order.",
    "idempotency_key_reused": "A different refund for this order was already made in this "
    "conversation.",
}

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


def shape_cancel(data: dict[str, Any]) -> dict[str, Any]:
    refund = data["refund"]
    return {
        "order_number": data["order_number"],
        "status": data["status"],
        "refunded": rupees(refund["amount_paise"]) if refund else "Nothing was paid",
    }


def shape_refund(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_number": data["order_number"],
        "refunded": rupees(data["refund"]["amount_paise"]),
        "reference": data["refund"]["reference"],
        "still_refundable": rupees(data["refundable_paise"]),
    }


# --- The tools ---------------------------------------------------------------------------


def make_tools(store: StoreClient, *, run_key: str | None = None) -> dict[str, Tool]:
    """The agent's tools by name, over this store.

    `run_key` names the agent run (its id in the worker). A refund's idempotency key is
    `{run_key}:{order}`: one refund per order per run, so a run that is resumed or retried
    (Step 5.2), or a model that asks twice, can't refund the same order twice. Without one
    (the CLI, tests), each make_tools() call gets a fresh key."""
    run_key = run_key or uuid.uuid4().hex

    async def lookup_order(args: OrderNumberArgs) -> dict[str, Any]:
        number = args.order_number.upper()
        return await _ask_store(number, lambda: store.get_order(number), shape_order)

    async def track_shipment(args: OrderNumberArgs) -> dict[str, Any]:
        number = args.order_number.upper()
        return await _ask_store(number, lambda: store.get_shipments(number), shape_shipments)

    async def get_payments(args: OrderNumberArgs) -> dict[str, Any]:
        number = args.order_number.upper()
        return await _ask_store(number, lambda: store.get_payments(number), shape_payments)

    async def cancel_order(args: OrderNumberArgs) -> dict[str, Any]:
        number = args.order_number.upper()
        return await _ask_store(number, lambda: store.cancel_order(number), shape_cancel)

    async def issue_refund(args: RefundArgs) -> dict[str, Any]:
        number = args.order_number.upper()
        key = f"{run_key}:{number}"
        return await _ask_store(
            number,
            lambda: store.create_refund(number, args.amount_paise, args.reason, key),
            shape_refund,
        )

    tools = [
        Tool(LOOKUP_ORDER_SCHEMA, OrderNumberArgs, lookup_order),
        Tool(TRACK_SHIPMENT_SCHEMA, OrderNumberArgs, track_shipment),
        Tool(GET_PAYMENTS_SCHEMA, OrderNumberArgs, get_payments),
        SEARCH_POLICY,
        Tool(CANCEL_ORDER_SCHEMA, OrderNumberArgs, cancel_order),
        Tool(ISSUE_REFUND_SCHEMA, RefundArgs, issue_refund),
    ]
    return {t.name: t for t in tools}


async def _ask_store(
    number: str,
    fetch: Callable[[], Awaitable[dict[str, Any]]],
    shape: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Call store-api and reshape the reply. A missing order or a refused action is a
    normal result the model reads; an unavailable store is a failed tool run with a safe
    message."""
    try:
        data = await fetch()
    except OrderNotFound:
        return order_not_found(number)
    except StoreConflict as exc:
        message = CONFLICT_MESSAGES.get(exc.code, "The store refused this for this order.")
        return {"error": exc.code, "message": message}
    except StoreUnavailable as exc:
        raise ToolFailed("store_unavailable", STORE_UNAVAILABLE_MESSAGE) from exc
    return shape(data)

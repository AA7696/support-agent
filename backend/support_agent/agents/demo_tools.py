"""Two fake tools for the hand-written agent (Step 3.1): look up an order, read a policy.

Fake on purpose: this step is about the loop, not HTTP. The data copies five of the
store's story orders; Step 3.3 replaces these with real store-api calls under the same
tool names.

Each tool has three parts:
- a JSON schema, which is all the model ever sees of it (name, description, arguments);
- a pydantic model, which checks the arguments the model actually sent (never trust them);
- the function that does the work and returns JSON text for the model to read.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, ValidationError

# --- What the model sees ----------------------------------------------------------------

# strict=True: OpenAI guarantees the arguments match the schema exactly. Strict mode needs
# every property listed in "required" and "additionalProperties": false.
LOOKUP_ORDER_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": "lookup_order",
    "description": (
        "Look up one order by its order number: status, items, total, shipment and refunds. "
        "Use it whenever the customer asks about a specific order."
    ),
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


class PolicyTopic(StrEnum):
    RETURNS = "returns"
    REFUNDS = "refunds"
    SHIPPING = "shipping"
    CANCELLATIONS = "cancellations"
    DAMAGED_OR_LOST = "damaged_or_lost"


SEARCH_POLICY_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": "search_policy",
    "description": (
        "Read the store's policy on one topic. Use it before telling the customer what "
        "they may or may not do; never guess a policy."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            # An enum: the model can only pick one of these, not invent a topic.
            "topic": {"type": "string", "enum": [t.value for t in PolicyTopic]},
        },
        "required": ["topic"],
        "additionalProperties": False,
    },
    "strict": True,
}

# --- What our code checks ---------------------------------------------------------------


class LookupOrderArgs(BaseModel):
    order_number: str = Field(min_length=1, max_length=20)


class SearchPolicyArgs(BaseModel):
    topic: PolicyTopic


# --- The data ---------------------------------------------------------------------------

POLICIES: dict[PolicyTopic, str] = {
    PolicyTopic.RETURNS: (
        "Unused items in their original packaging can be returned within 30 days of "
        "delivery. We arrange a free pickup. Orders that are not yet delivered can't be "
        "returned; they can be cancelled if they haven't shipped."
    ),
    PolicyTopic.REFUNDS: (
        "Refunds go back to the original payment method within 5-7 business days of the "
        "returned item reaching our warehouse. Cash-on-delivery orders are refunded by bank "
        "transfer."
    ),
    PolicyTopic.SHIPPING: (
        "Orders ship within 2 business days and arrive in 3-7 days. The delivery address "
        "can be changed only before the order ships."
    ),
    PolicyTopic.CANCELLATIONS: (
        "An order can be cancelled until it ships; anything paid is refunded in full. "
        "After shipping, wait for delivery and return it instead."
    ),
    PolicyTopic.DAMAGED_OR_LOST: (
        "Report a damaged parcel within 48 hours of delivery for a free replacement or a "
        "full refund. A parcel 5 or more days past its estimated delivery date is treated "
        "as lost and refunded in full after a carrier check."
    ),
}


def _rupees(amount: int) -> str:
    return f"₹{amount:,}"


def demo_orders(today: date) -> dict[str, dict[str, Any]]:
    """Five of the store's story orders, with dates relative to `today`."""

    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    return {
        "ORD-10001": {
            "order_number": "ORD-10001",
            "status": "delivered",
            "placed_on": day(-12),
            "items": [
                {"name": "Stainless Steel Water Bottle 1L", "quantity": 2, "price": _rupees(549)},
                {"name": "Ceramic Coffee Mug, Set of 2", "quantity": 1, "price": _rupees(449)},
            ],
            "total": _rupees(1547),
            "shipment": {"carrier": "BlueDart", "status": "delivered", "delivered_on": day(-8)},
            "refunds": [],
        },
        "ORD-10002": {
            "order_number": "ORD-10002",
            "status": "shipped",
            "placed_on": day(-3),
            "items": [{"name": "LED Desk Lamp", "quantity": 1, "price": _rupees(1199)}],
            "total": _rupees(1199),
            "shipment": {"carrier": "Delhivery", "status": "in_transit", "estimated": day(1)},
            "refunds": [],
        },
        "ORD-10004": {
            "order_number": "ORD-10004",
            "status": "shipped",
            "placed_on": day(-4),
            "items": [{"name": "Backpack 30L", "quantity": 1, "price": _rupees(1799)}],
            "total": _rupees(1799),
            "shipment": {"carrier": "Ekart", "status": "out_for_delivery", "estimated": day(0)},
            "refunds": [],
        },
        "ORD-10006": {
            "order_number": "ORD-10006",
            "status": "delivered",
            "placed_on": day(-25),
            "items": [{"name": "Cotton Kurta", "quantity": 1, "price": _rupees(999)}],
            "total": _rupees(999),
            "shipment": {"carrier": "BlueDart", "status": "delivered", "delivered_on": day(-21)},
            "refunds": [{"amount": _rupees(999), "reason": "Returned: wrong size", "on": day(-15)}],
        },
        "ORD-10009": {
            "order_number": "ORD-10009",
            "status": "shipped",
            "placed_on": day(-14),
            "items": [{"name": "Smart Fitness Band", "quantity": 1, "price": _rupees(2999)}],
            "total": _rupees(2999),
            "shipment": {"carrier": "India Post", "status": "lost", "estimated": day(-7)},
            "refunds": [],
        },
    }


# --- The tools --------------------------------------------------------------------------


@dataclass(frozen=True)
class Tool:
    schema: dict[str, Any]
    args_model: type[BaseModel]
    run: Callable[[Any], dict[str, Any]]  # takes the validated args, returns a JSON object

    @property
    def name(self) -> str:
        return str(self.schema["name"])


class ToolInputError(Exception):
    """The model's arguments were not valid JSON or didn't match the tool's arguments."""


def make_tools(today: date) -> dict[str, Tool]:
    """The tools by name. `today` fixes the order dates (tests pass a fixed day)."""
    orders = demo_orders(today)

    def lookup_order(args: LookupOrderArgs) -> dict[str, Any]:
        number = args.order_number.strip().upper()
        if number not in orders:
            # An expected outcome, not a failure: the model reads it and tells the customer.
            return {"error": "order_not_found", "message": f"No order {number}"}
        return orders[number]

    def search_policy(args: SearchPolicyArgs) -> dict[str, Any]:
        return {"topic": args.topic.value, "policy": POLICIES[args.topic]}

    tools = [
        Tool(LOOKUP_ORDER_SCHEMA, LookupOrderArgs, lookup_order),
        Tool(SEARCH_POLICY_SCHEMA, SearchPolicyArgs, search_policy),
    ]
    return {t.name: t for t in tools}


def parse_args(tool: Tool, raw: str) -> BaseModel:
    """Turn the model's JSON text into checked arguments, or raise ToolInputError."""
    try:
        return tool.args_model.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ToolInputError(str(exc)) from exc

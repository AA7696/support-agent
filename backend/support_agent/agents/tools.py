"""What every tool is made of, plus the one tool that needs no store: the policies.

Each tool has three parts:
- a JSON schema, which is all the model ever sees of it (name, description, arguments);
- a pydantic model, which checks the arguments the model actually sent (never trust them);
- an async function that does the work and returns a JSON object for the model to read.

`run` is async because tools wait on the network (store-api). A blocking call inside
async code would freeze every other conversation in the same process while it waits.
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError


@dataclass(frozen=True)
class Tool:
    schema: dict[str, Any]
    args_model: type[BaseModel]
    run: Callable[[Any], Awaitable[dict[str, Any]]]  # validated args -> a JSON object

    @property
    def name(self) -> str:
        return str(self.schema["name"])


class ToolInputError(Exception):
    """The model's arguments were not valid JSON or didn't match the tool's arguments."""


class ToolFailed(Exception):
    """The tool couldn't do its job (e.g. the store is down). The error and message go
    back to the model, and the trace marks the run as failed. Raise it only with text that
    is safe for the model and the customer to see."""

    def __init__(self, error: str, message: str):
        super().__init__(message)
        self.error = error
        self.message = message


def parse_args(tool: Tool, raw: str) -> BaseModel:
    """Turn the model's JSON text into checked arguments, or raise ToolInputError."""
    try:
        return tool.args_model.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ToolInputError(str(exc)) from exc


def rupees(paise: int) -> str:
    """119900 -> "₹1,199"; 54950 -> "₹549.50". Models get amounts ready to read, not
    paise to divide (they are unreliable at arithmetic)."""
    whole, fraction = divmod(paise, 100)
    return f"₹{whole:,}" if fraction == 0 else f"₹{whole:,}.{fraction:02d}"


# --- search_policy: the support system's own rules (D-023: policy is not the store's) -------


class PolicyTopic(StrEnum):
    RETURNS = "returns"
    REFUNDS = "refunds"
    SHIPPING = "shipping"
    CANCELLATIONS = "cancellations"
    DAMAGED_OR_LOST = "damaged_or_lost"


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

# strict=True: OpenAI guarantees the arguments match the schema exactly. Strict mode needs
# every property listed in "required" and "additionalProperties": false.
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


class SearchPolicyArgs(BaseModel):
    topic: PolicyTopic


async def _search_policy(args: SearchPolicyArgs) -> dict[str, Any]:
    return {"topic": args.topic.value, "policy": POLICIES[args.topic]}


SEARCH_POLICY = Tool(SEARCH_POLICY_SCHEMA, SearchPolicyArgs, _search_policy)

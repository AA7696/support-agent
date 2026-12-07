"""The API contract: what callers send and receive.

These are separate from the database models on purpose: internal ids never leave
the service, and a column can change without changing what callers see.
Money is always integer paise plus a currency.
"""

from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from store_api.models import (
    OrderStatus,
    PaymentKind,
    PaymentMethod,
    PaymentStatus,
    ShipmentStatus,
)


class Schema(BaseModel):
    # from_attributes lets a schema be built straight from a database object.
    model_config = ConfigDict(from_attributes=True)


# --- Shared pieces ------------------------------------------------------------

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
PostalCode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[1-9][0-9]{5}$")]


class Address(Schema):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    line1: Text
    line2: Text | None = None
    city: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    state: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    postal_code: PostalCode = Field(description="Indian PIN code: 6 digits, not starting with 0")


# --- Orders -------------------------------------------------------------------


class ProductOut(Schema):
    """One product in the catalogue (Step 7.1, for the store page)."""

    sku: str
    name: str
    price_paise: int
    currency: str = "INR"


class OrderSummary(Schema):
    """One line in a customer's order list."""

    order_number: str
    status: OrderStatus
    total_paise: int
    currency: str
    placed_at: datetime
    item_count: int


class OrderItemOut(Schema):
    sku: str
    name: str
    quantity: int
    unit_price_paise: int = Field(description="Price per unit when the order was placed")


class OrderDetail(Schema):
    order_number: str
    status: OrderStatus
    customer_name: str
    customer_email: str
    items: list[OrderItemOut]
    shipping_address: Address
    total_paise: int
    currency: str
    placed_at: datetime
    updated_at: datetime


# --- Shipments ----------------------------------------------------------------


class ShipmentOut(Schema):
    carrier: str
    tracking_number: str
    status: ShipmentStatus
    shipped_at: datetime | None
    estimated_delivery: date | None
    delivered_at: datetime | None


class OrderShipments(Schema):
    order_number: str
    order_status: OrderStatus
    shipments: list[ShipmentOut]


# --- Payments -----------------------------------------------------------------


class PaymentOut(Schema):
    reference: str
    kind: PaymentKind
    status: PaymentStatus
    method: PaymentMethod
    amount_paise: int
    reason: str | None
    created_at: datetime


class OrderPayments(Schema):
    order_number: str
    currency: str
    paid_paise: int = Field(description="Succeeded charges")
    refunded_paise: int = Field(description="Succeeded refunds")
    refundable_paise: int = Field(description="paid - refunded: the most a new refund can be")
    payments: list[PaymentOut]


# --- Action results -----------------------------------------------------------


class CancelResult(Schema):
    order_number: str
    status: OrderStatus
    refund: PaymentOut | None = Field(description="The refund for what was paid, if anything")


class RefundRequest(Schema):
    amount_paise: int | None = Field(
        default=None, gt=0, description="Leave out to refund everything still refundable"
    )
    reason: Text = Field(description="Why the refund is given; shown in the payment history")


class RefundResult(Schema):
    order_number: str
    refund: PaymentOut
    refundable_paise: int = Field(description="What can still be refunded after this one")

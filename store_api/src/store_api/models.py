"""The store's tables, as SQLAlchemy classes.

Money is whole paise in integers (100 paise = 1 rupee), never floats.
Status columns hold text from a fixed list, enforced by a CHECK constraint.
"""

from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    MetaData,
    String,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# --- Allowed values for status columns ---------------------------------------


class OrderStatus(StrEnum):
    PENDING_PAYMENT = "pending_payment"  # placed, payment not succeeded yet
    PROCESSING = "processing"  # paid, being packed; address can still change
    SHIPPED = "shipped"  # handed to the carrier
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class PaymentKind(StrEnum):
    CHARGE = "charge"  # money in from the customer
    REFUND = "refund"  # money back to the customer


class PaymentStatus(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class PaymentMethod(StrEnum):
    CARD = "card"
    UPI = "upi"
    NETBANKING = "netbanking"
    COD = "cod"  # cash on delivery


class ShipmentStatus(StrEnum):
    LABEL_CREATED = "label_created"  # packed, carrier not collected yet
    IN_TRANSIT = "in_transit"
    OUT_FOR_DELIVERY = "out_for_delivery"
    DELIVERED = "delivered"
    DAMAGED = "damaged"  # carrier reported the parcel damaged
    LOST = "lost"  # carrier lost the parcel


def status_column(enum_cls: type[StrEnum]) -> Enum:
    """Store an enum as plain text plus a CHECK constraint listing the allowed values.

    native_enum=False avoids Postgres ENUM types, which are awkward to change later.
    values_callable stores the lowercase values ("in_transit"), not the names.
    """
    return Enum(
        enum_cls,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda cls: [member.value for member in cls],
    )


# --- Base class ---------------------------------------------------------------

# Predictable names for constraints and indexes, e.g. "fk_orders_customer_id_customers".
# Without this Postgres invents names, and later changes are harder to write.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# --- Tables -------------------------------------------------------------------


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    orders: Mapped[list["Order"]] = relationship(back_populates="customer")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (CheckConstraint("price_paise > 0", name="price_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    price_paise: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(default=True)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (CheckConstraint("total_paise >= 0", name="total_not_negative"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # What the customer sees and quotes, e.g. "ORD-10042". The id stays internal.
    order_number: Mapped[str] = mapped_column(String(20), unique=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    status: Mapped[OrderStatus] = mapped_column(status_column(OrderStatus))

    # Shipping address, copied onto the order when it is placed. An address change
    # (Step 1.2) edits these columns, not the customer's details.
    ship_name: Mapped[str] = mapped_column(String(120))
    ship_line1: Mapped[str] = mapped_column(String(200))
    ship_line2: Mapped[str | None] = mapped_column(String(200))
    ship_city: Mapped[str] = mapped_column(String(100))
    ship_state: Mapped[str] = mapped_column(String(100))
    ship_postal_code: Mapped[str] = mapped_column(String(10))

    # Saved, not recalculated: it must match what was charged even if items change.
    total_paise: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="INR")
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    customer: Mapped[Customer] = relationship(back_populates="orders")
    items: Mapped[list["OrderItem"]] = relationship(back_populates="order")
    payments: Mapped[list["Payment"]] = relationship(back_populates="order")
    shipments: Mapped[list["Shipment"]] = relationship(back_populates="order")


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price_paise >= 0", name="unit_price_not_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    quantity: Mapped[int] = mapped_column(Integer)
    # The price when the order was placed. Product prices change; this must not.
    unit_price_paise: Mapped[int] = mapped_column(Integer)

    order: Mapped[Order] = relationship(back_populates="items")
    product: Mapped[Product] = relationship()


class Payment(Base):
    """Charges and refunds both live here. Refundable amount for an order =
    succeeded charges - succeeded refunds, which is one SUM query."""

    __tablename__ = "payments"
    __table_args__ = (CheckConstraint("amount_paise > 0", name="amount_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    kind: Mapped[PaymentKind] = mapped_column(status_column(PaymentKind))
    status: Mapped[PaymentStatus] = mapped_column(status_column(PaymentStatus))
    method: Mapped[PaymentMethod] = mapped_column(status_column(PaymentMethod))
    amount_paise: Mapped[int] = mapped_column(Integer)  # always positive; kind gives direction
    # The payment provider's id for this transaction, e.g. "pay_7Kx2..." or "rfnd_...".
    reference: Mapped[str] = mapped_column(String(40), unique=True)
    # Set on refunds by the caller (Step 1.2). A repeat request with the same key
    # hits this unique constraint instead of refunding twice.
    idempotency_key: Mapped[str | None] = mapped_column(String(80), unique=True)
    # A hash of what the refund request asked for. A retry with the same key must ask
    # for the same thing; the same key with a different request is refused.
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(String(200))  # why a refund was given
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    order: Mapped[Order] = relationship(back_populates="payments")


class Shipment(Base):
    __tablename__ = "shipments"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    carrier: Mapped[str] = mapped_column(String(40))
    tracking_number: Mapped[str] = mapped_column(String(40), unique=True)
    status: Mapped[ShipmentStatus] = mapped_column(status_column(ShipmentStatus))
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    estimated_delivery: Mapped[date | None] = mapped_column(Date)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    order: Mapped[Order] = relationship(back_populates="shipments")

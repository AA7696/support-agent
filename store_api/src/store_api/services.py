"""Business rules. No HTTP here: functions take a session and return database
objects or raise StoreError, so they can be tested directly (Step 1.3)."""

import hashlib
import json
import secrets
import string
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from store_api import schemas
from store_api.errors import Conflict, NotFound
from store_api.models import (
    Customer,
    Order,
    OrderItem,
    OrderStatus,
    Payment,
    PaymentKind,
    PaymentStatus,
    Product,
)

# Before the parcel leaves the warehouse, the address can change and the order can be cancelled.
NOT_YET_SHIPPED = {OrderStatus.PENDING_PAYMENT, OrderStatus.PROCESSING}

# --- Lookups ------------------------------------------------------------------


def get_order(session: Session, order_number: str, *, lock: bool = False) -> Order:
    """Load an order with everything the responses need, or raise 404.

    lock=True takes a row lock (SELECT ... FOR UPDATE) until the transaction ends,
    so two requests changing the same order run one after the other.
    """
    query = (
        select(Order)
        .where(Order.order_number == order_number.upper())
        .options(
            # Load related rows in a few extra queries now, instead of one query
            # per row later when the response is built (the "N+1" problem).
            selectinload(Order.customer),
            selectinload(Order.items).selectinload(OrderItem.product),
            selectinload(Order.payments),
            selectinload(Order.shipments),
        )
    )
    if lock:
        query = query.with_for_update(of=Order)
    order = session.scalar(query)
    if order is None:
        raise NotFound("order_not_found", f"No order {order_number!r}")
    return order


def list_products(session: Session) -> list[Product]:
    """What the shop sells today: active products, by name."""
    return list(session.scalars(select(Product).where(Product.active).order_by(Product.name)))


def list_orders_for_email(session: Session, email: str) -> list[Order]:
    """A customer's orders, newest first. Unknown email -> empty list, not 404:
    the API shouldn't reveal which emails are customers."""
    return list(
        session.scalars(
            select(Order)
            .join(Order.customer)
            .where(Customer.email == email.strip().lower())
            .options(selectinload(Order.items))
            .order_by(Order.placed_at.desc())
        )
    )


# --- Money --------------------------------------------------------------------


def paid_paise(order: Order) -> int:
    return sum(
        p.amount_paise
        for p in order.payments
        if p.kind == PaymentKind.CHARGE and p.status == PaymentStatus.SUCCEEDED
    )


def refunded_paise(order: Order) -> int:
    return sum(
        p.amount_paise
        for p in order.payments
        if p.kind == PaymentKind.REFUND and p.status == PaymentStatus.SUCCEEDED
    )


def refundable_paise(order: Order) -> int:
    return paid_paise(order) - refunded_paise(order)


def sorted_payments(order: Order) -> list[Payment]:
    return sorted(order.payments, key=lambda p: p.created_at)


def new_reference(prefix: str) -> str:
    """A provider-style id such as 'rfnd_K3x9...'. Random, unlike the seed's references."""
    chars = string.ascii_letters + string.digits
    return prefix + "".join(secrets.choice(chars) for _ in range(14))


def add_refund(order: Order, amount_paise: int, reason: str, idempotency_key: str) -> Payment:
    """Append a succeeded refund, sent back the way the money came in."""
    charge = next(
        p
        for p in order.payments
        if p.kind == PaymentKind.CHARGE and p.status == PaymentStatus.SUCCEEDED
    )
    refund = Payment(
        kind=PaymentKind.REFUND,
        status=PaymentStatus.SUCCEEDED,
        method=charge.method,
        amount_paise=amount_paise,
        reference=new_reference("rfnd_"),
        idempotency_key=idempotency_key,
        reason=reason,
        created_at=datetime.now(UTC),
    )
    order.payments.append(refund)
    return refund


# --- Actions ------------------------------------------------------------------


def change_address(session: Session, order_number: str, address: schemas.Address) -> Order:
    """Replace the shipping address. Allowed only before the order ships.

    Idempotent by nature: setting the same address twice leaves the same result.
    """
    order = get_order(session, order_number, lock=True)
    if order.status not in NOT_YET_SHIPPED:
        raise Conflict(
            "address_locked",
            f"Order {order.order_number} is {order.status.value}; "
            "the address can only change before it ships",
        )
    order.ship_name = address.name
    order.ship_line1 = address.line1
    order.ship_line2 = address.line2
    order.ship_city = address.city
    order.ship_state = address.state
    order.ship_postal_code = address.postal_code
    session.commit()
    return order


def cancellation_key(order: Order) -> str:
    """The idempotency key of a cancellation's refund. One per order, so even two
    cancel requests racing each other can only ever create one refund."""
    return f"cancel-{order.order_number}"


def cancel_order(session: Session, order_number: str) -> tuple[Order, Payment | None]:
    """Cancel an order that hasn't shipped, refunding whatever was paid.

    Returns the order and the refund (None if nothing had been paid).
    Cancelling an already-cancelled order changes nothing and returns it as it is.
    """
    order = get_order(session, order_number, lock=True)
    key = cancellation_key(order)

    if order.status == OrderStatus.CANCELLED:
        existing = next((p for p in order.payments if p.idempotency_key == key), None)
        return order, existing

    if order.status not in NOT_YET_SHIPPED:
        raise Conflict(
            "cannot_cancel",
            f"Order {order.order_number} is {order.status.value}; "
            "only orders that haven't shipped can be cancelled",
        )

    order.status = OrderStatus.CANCELLED
    # A payment still waiting (e.g. cash on delivery) will now never be collected.
    for p in order.payments:
        if p.kind == PaymentKind.CHARGE and p.status == PaymentStatus.PENDING:
            p.status = PaymentStatus.FAILED

    refund = None
    if (amount := refundable_paise(order)) > 0:
        refund = add_refund(order, amount, "Order cancelled", key)
    session.commit()
    return order, refund


def refund_fingerprint(order_number: str, amount_paise: int | None, reason: str) -> str:
    """Hash of what a refund request asked for. "Refund everything" (None) is kept
    distinct from an explicit amount, even if the two happen to be equal."""
    body = json.dumps([order_number, amount_paise, reason])
    return hashlib.sha256(body.encode()).hexdigest()


def find_by_key(session: Session, key: str) -> Payment | None:
    return session.scalar(select(Payment).where(Payment.idempotency_key == key))


def replay_or_refuse(existing: Payment, fingerprint: str) -> tuple[Payment, bool]:
    """A request whose key was used before: same request -> the original refund,
    different request -> 409."""
    if existing.request_fingerprint != fingerprint:
        raise Conflict(
            "idempotency_key_reused",
            "This Idempotency-Key was already used for a different request",
        )
    return existing, True


def create_refund(
    session: Session,
    order_number: str,
    amount_paise: int | None,
    reason: str,
    idempotency_key: str,
) -> tuple[Payment, bool]:
    """Refund part or all of what was paid. Returns (refund, replayed).

    Safe to retry: the same Idempotency-Key with the same request returns the first
    refund (replayed=True) instead of moving money again.
    """
    # Lock the order: concurrent refunds on it run one at a time, so two refunds
    # can't both see the same "refundable" amount and together exceed it.
    order = get_order(session, order_number, lock=True)
    fingerprint = refund_fingerprint(order.order_number, amount_paise, reason)

    if existing := find_by_key(session, idempotency_key):
        return replay_or_refuse(existing, fingerprint)

    refundable = refundable_paise(order)
    if refundable == 0:
        raise Conflict(
            "nothing_to_refund", f"Order {order.order_number} has nothing left to refund"
        )
    amount = refundable if amount_paise is None else amount_paise
    if amount > refundable:
        raise Conflict(
            "exceeds_refundable",
            f"Requested {amount} paise but only {refundable} paise can be refunded",
        )

    refund = add_refund(order, amount, reason, idempotency_key)
    refund.request_fingerprint = fingerprint
    try:
        session.commit()
    except IntegrityError:
        # The same key was committed by another request a moment ago (e.g. on a
        # different order, which our lock doesn't cover). The unique constraint
        # stopped a second refund; answer as a replay of that one.
        session.rollback()
        existing = find_by_key(session, idempotency_key)
        if existing is None:
            raise
        return replay_or_refuse(existing, fingerprint)
    return refund, False

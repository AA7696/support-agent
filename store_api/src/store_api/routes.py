"""HTTP layer: parse the request, call a service, return a schema. No business rules here."""

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, Query, Response, status
from sqlalchemy.orm import Session

from store_api import services
from store_api.auth import require_token
from store_api.db import get_session
from store_api.models import Order
from store_api.schemas import (
    Address,
    CancelResult,
    OrderDetail,
    OrderItemOut,
    OrderPayments,
    OrderShipments,
    OrderSummary,
    PaymentOut,
    ProductOut,
    RefundRequest,
    RefundResult,
    ShipmentOut,
)

# Every route on this router needs the service token.
router = APIRouter(prefix="/orders", tags=["orders"], dependencies=[Depends(require_token)])

# The catalogue, for the store page (Step 7.1). Also behind the token: only the shop's own
# site calls this API.
products_router = APIRouter(
    prefix="/products", tags=["products"], dependencies=[Depends(require_token)]
)

SessionDep = Annotated[Session, Depends(get_session)]

# Documented error responses, so /docs shows them for each endpoint.
Responses = dict[int | str, dict[str, Any]]
UNAUTHORIZED: Responses = {401: {"description": "Missing or invalid service token"}}
NOT_FOUND: Responses = {404: {"description": "No such order"}}
CONFLICT: Responses = {409: {"description": "The order's current state doesn't allow this"}}


# --- Converting database objects to the contract ------------------------------


def order_detail(order: Order) -> OrderDetail:
    return OrderDetail(
        order_number=order.order_number,
        status=order.status,
        customer_name=order.customer.name,
        customer_email=order.customer.email,
        items=[
            OrderItemOut(
                sku=i.product.sku,
                name=i.product.name,
                quantity=i.quantity,
                unit_price_paise=i.unit_price_paise,
            )
            for i in order.items
        ],
        shipping_address=Address(
            name=order.ship_name,
            line1=order.ship_line1,
            line2=order.ship_line2,
            city=order.ship_city,
            state=order.ship_state,
            postal_code=order.ship_postal_code,
        ),
        total_paise=order.total_paise,
        currency=order.currency,
        placed_at=order.placed_at,
        updated_at=order.updated_at,
    )


def order_payments(order: Order) -> OrderPayments:
    return OrderPayments(
        order_number=order.order_number,
        currency=order.currency,
        paid_paise=services.paid_paise(order),
        refunded_paise=services.refunded_paise(order),
        refundable_paise=services.refundable_paise(order),
        payments=[PaymentOut.model_validate(p) for p in services.sorted_payments(order)],
    )


# --- Read endpoints -----------------------------------------------------------


@products_router.get("", responses=UNAUTHORIZED)
def list_products(session: SessionDep) -> list[ProductOut]:
    """Every product on sale, by name. Withdrawn products are left out."""
    return [ProductOut.model_validate(p) for p in services.list_products(session)]


@router.get("", responses=UNAUTHORIZED)
def list_orders(
    session: SessionDep,
    email: Annotated[str, Query(min_length=3, max_length=255, description="Customer's email")],
) -> list[OrderSummary]:
    """A customer's orders, newest first. An unknown email returns an empty list."""
    return [
        OrderSummary(
            order_number=o.order_number,
            status=o.status,
            total_paise=o.total_paise,
            currency=o.currency,
            placed_at=o.placed_at,
            item_count=sum(i.quantity for i in o.items),
        )
        for o in services.list_orders_for_email(session, email)
    ]


@router.get("/{order_number}", responses=UNAUTHORIZED | NOT_FOUND)
def get_order(session: SessionDep, order_number: str) -> OrderDetail:
    """Order details: status, items, shipping address and total."""
    return order_detail(services.get_order(session, order_number))


@router.get("/{order_number}/shipments", responses=UNAUTHORIZED | NOT_FOUND)
def get_shipments(session: SessionDep, order_number: str) -> OrderShipments:
    """Carrier, tracking number, status and expected delivery date."""
    order = services.get_order(session, order_number)
    return OrderShipments(
        order_number=order.order_number,
        order_status=order.status,
        shipments=[ShipmentOut.model_validate(s) for s in order.shipments],
    )


@router.get("/{order_number}/payments", responses=UNAUTHORIZED | NOT_FOUND)
def get_payments(session: SessionDep, order_number: str) -> OrderPayments:
    """Charges and refunds, and how much can still be refunded."""
    return order_payments(services.get_order(session, order_number))


# --- Actions ------------------------------------------------------------------


@router.put("/{order_number}/shipping-address", responses=UNAUTHORIZED | NOT_FOUND | CONFLICT)
def change_shipping_address(
    session: SessionDep, order_number: str, address: Annotated[Address, Body()]
) -> OrderDetail:
    """Replace the whole shipping address. Only before the order ships;
    otherwise 409 `address_locked`."""
    return order_detail(services.change_address(session, order_number, address))


@router.post("/{order_number}/cancel", responses=UNAUTHORIZED | NOT_FOUND | CONFLICT)
def cancel_order(session: SessionDep, order_number: str) -> CancelResult:
    """Cancel an order that hasn't shipped; anything paid is refunded in full.
    Cancelling an already-cancelled order returns it unchanged. After shipping: 409
    `cannot_cancel`."""
    order, refund = services.cancel_order(session, order_number)
    return CancelResult(
        order_number=order.order_number,
        status=order.status,
        refund=None if refund is None else PaymentOut.model_validate(refund),
    )


IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=80,
        description="A unique id for this refund, e.g. a UUID. Retrying with the same key "
        "and the same body returns the original refund instead of refunding again.",
    ),
]


@router.post(
    "/{order_number}/refunds",
    status_code=status.HTTP_201_CREATED,
    responses=UNAUTHORIZED
    | NOT_FOUND
    | CONFLICT
    | {200: {"description": "A retry: the refund already made with this Idempotency-Key"}},
)
def create_refund(
    session: SessionDep,
    response: Response,
    order_number: str,
    body: RefundRequest,
    idempotency_key: IdempotencyKey,
) -> RefundResult:
    """Refund part or all of what was paid, back to the original payment method.

    201: refund created. 200 with `Idempotent-Replayed: true`: a retry, nothing new
    happened. 409: `exceeds_refundable`, `nothing_to_refund` or `idempotency_key_reused`.
    """
    refund, replayed = services.create_refund(
        session, order_number, body.amount_paise, body.reason, idempotency_key
    )
    if replayed:
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotent-Replayed"] = "true"
    order = services.get_order(session, order_number)
    return RefundResult(
        order_number=order.order_number,
        refund=PaymentOut.model_validate(refund),
        refundable_paise=services.refundable_paise(order),
    )

"""The money helpers, called directly on the services (no HTTP)."""

import pytest
from sqlalchemy.orm import Session

from store_api import services


@pytest.mark.parametrize(
    ("order_number", "paid", "refunded", "refundable"),
    [
        ("ORD-10001", 154700, 0, 154700),  # paid, nothing refunded
        ("ORD-10005", 134800, 134800, 0),  # cancelled and refunded
        ("ORD-10007", 229800, 79900, 149900),  # partly refunded
        ("ORD-10010", 0, 0, 0),  # card declined: a failed charge isn't money in
        ("ORD-10012", 0, 0, 0),  # cash on delivery, not collected yet
    ],
)
def test_paid_refunded_refundable(
    session: Session, order_number: str, paid: int, refunded: int, refundable: int
) -> None:
    order = services.get_order(session, order_number)
    assert services.paid_paise(order) == paid
    assert services.refunded_paise(order) == refunded
    assert services.refundable_paise(order) == refundable


def test_fingerprint_is_stable_for_the_same_request() -> None:
    a = services.refund_fingerprint("ORD-10008", 54900, "Dent")
    assert a == services.refund_fingerprint("ORD-10008", 54900, "Dent")
    assert len(a) == 64  # SHA-256 in hex


@pytest.mark.parametrize(
    "other",
    [
        ("ORD-10001", 54900, "Dent"),
        ("ORD-10008", 54901, "Dent"),
        ("ORD-10008", 54900, "dent"),
        ("ORD-10008", None, "Dent"),  # "everything left" differs from any explicit amount
    ],
)
def test_fingerprint_changes_with_any_part_of_the_request(
    other: tuple[str, int | None, str],
) -> None:
    assert services.refund_fingerprint("ORD-10008", 54900, "Dent") != services.refund_fingerprint(
        *other
    )


def test_references_are_random_and_provider_style() -> None:
    refs = {services.new_reference("rfnd_") for _ in range(1000)}
    assert len(refs) == 1000
    assert all(r.startswith("rfnd_") and len(r) == 19 for r in refs)

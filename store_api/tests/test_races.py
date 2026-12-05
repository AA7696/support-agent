"""Concurrency: requests that arrive at the same moment.

Each thread gets its own database connection and session that really commits.
A Barrier holds the threads until all are ready, then releases them together,
so they really do hit the database at the same time.
"""

import threading
from collections import Counter
from collections.abc import Callable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from store_api import services
from store_api.errors import StoreError
from store_api.models import Order, Payment, PaymentKind

SessionFactory = Callable[[], Session]


def run_together(n: int, action: Callable[[int], Any]) -> list[tuple[str, Any]]:
    """Run action(0..n-1) in n threads released at the same instant.
    Returns ("ok", result) or ("error", code) per thread."""
    barrier = threading.Barrier(n)
    results: list[tuple[str, Any]] = [("missing", None)] * n

    def worker(i: int) -> None:
        barrier.wait()
        try:
            results[i] = ("ok", action(i))
        except StoreError as exc:
            results[i] = ("error", exc.code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def refund_count(sessions: SessionFactory, order_number: str) -> tuple[int, int]:
    """(number of refunds, total refunded paise) for an order, read fresh."""
    with sessions() as s:
        row = s.execute(
            select(func.count(), func.coalesce(func.sum(Payment.amount_paise), 0))
            .join(Payment.order)
            .where(Order.order_number == order_number, Payment.kind == PaymentKind.REFUND)
        ).one()
        return row[0], row[1]


def test_identical_retries_at_once_refund_once(committing_sessions: SessionFactory) -> None:
    def retry(_: int) -> tuple[str, bool]:
        with committing_sessions() as s:
            refund, replayed = services.create_refund(
                s, "ORD-10011", 100000, "Headphones crackle", "race-same-key-1"
            )
            return refund.reference, replayed

    results = run_together(8, retry)

    assert all(kind == "ok" for kind, _ in results), results
    references = {ref for _, (ref, _) in results}
    assert len(references) == 1  # everyone got the same refund back
    assert sorted(replayed for _, (_, replayed) in results) == [False] + [True] * 7
    assert refund_count(committing_sessions, "ORD-10011") == (1, 100000)


def test_different_refunds_at_once_never_exceed_what_was_paid(
    committing_sessions: SessionFactory,
) -> None:
    def full_refund(i: int) -> str:
        with committing_sessions() as s:
            refund, _ = services.create_refund(s, "ORD-10001", None, "Full", f"race-diff-{i:04}")
            return refund.reference

    results = run_together(5, full_refund)

    assert Counter(kind for kind, _ in results) == {"ok": 1, "error": 4}
    assert {code for kind, code in results if kind == "error"} == {"nothing_to_refund"}
    assert refund_count(committing_sessions, "ORD-10001") == (1, 154700)  # exactly what was paid


def test_same_key_on_two_orders_at_once_refunds_only_one(
    committing_sessions: SessionFactory,
) -> None:
    # The order locks don't overlap here, so this exercises the last line of defence:
    # the unique constraint on idempotency_key, and the IntegrityError handling.
    orders = ["ORD-10001", "ORD-10011"]

    def refund_with_shared_key(i: int) -> str:
        with committing_sessions() as s:
            refund, _ = services.create_refund(s, orders[i], 10000, "x", "race-shared-key")
            return refund.reference

    results = run_together(2, refund_with_shared_key)

    assert sorted(kind for kind, _ in results) == ["error", "ok"]
    assert [code for kind, code in results if kind == "error"] == ["idempotency_key_reused"]
    total = sum(refund_count(committing_sessions, o)[0] for o in orders)
    assert total == 1


def test_cancels_at_once_create_one_refund(committing_sessions: SessionFactory) -> None:
    def cancel(_: int) -> str | None:
        with committing_sessions() as s:
            _order, refund = services.cancel_order(s, "ORD-10003")
            return None if refund is None else refund.reference

    results = run_together(5, cancel)

    assert all(kind == "ok" for kind, _ in results), results
    assert len({ref for _, ref in results}) == 1
    assert refund_count(committing_sessions, "ORD-10003") == (1, 249900)

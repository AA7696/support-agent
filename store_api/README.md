# store_api

The mock online store. It owns its own `store` database and plays an outside system: the
support backend never reads its tables, only its HTTP API.

```bash
uv sync               # install dependencies from uv.lock
uv run store-reset    # create the store database if needed, rebuild the tables, load seed data
uv run store-api      # start the HTTP API on http://127.0.0.1:8001 (docs at /docs)
uv run pytest         # tests + coverage (uses a separate store_test database)
uv run ruff check src tests && uv run ruff format src tests   # lint and format
uv run mypy src tests # type-check (strict)
```

Needs Postgres from the repo's Docker Compose (`docker compose up -d`). The connection comes from
`STORE_DATABASE_URL` in the repo's `.env`.

## HTTP API

Every endpoint except `/health` needs `Authorization: Bearer <STORE_API_TOKEN>` (from `.env`).
In `/docs`, click **Authorize** and paste the token.

| Method and path | Does |
|---|---|
| `GET /health` | Liveness check, no token |
| `GET /products` | Products on sale, by name (withdrawn ones left out; for the store page) |
| `GET /orders?email=` | A customer's orders, newest first (unknown email: empty list) |
| `GET /orders/{order_number}` | Status, items, shipping address, total |
| `GET /orders/{order_number}/shipments` | Carrier, tracking, status, expected delivery |
| `GET /orders/{order_number}/payments` | Charges, refunds, amount still refundable |
| `PUT /orders/{order_number}/shipping-address` | Replace the address; only before shipping |
| `POST /orders/{order_number}/cancel` | Cancel before shipping; anything paid is refunded in full |
| `POST /orders/{order_number}/refunds` | Refund part or all; needs an `Idempotency-Key` header |

Money is integer paise (`54900` = Rs 549.00). Every error has the shape
`{"error": {"code": "...", "message": "..."}}`; branch on `code`, show `message`.

| Status | Codes |
|---|---|
| 401 | `unauthorized` |
| 404 | `order_not_found` |
| 409 | `address_locked`, `cannot_cancel`, `exceeds_refundable`, `nothing_to_refund`, `idempotency_key_reused` |
| 422 | `invalid_request` (with a `details` list of fields) |
| 500 | `internal_error` (details only in the server log) |

**Refund retries:** send a new unique `Idempotency-Key` (e.g. a UUID) for each refund you
intend. If the response is lost, retry with the same key and body: you get the original
refund back (`200` with `Idempotent-Replayed: true`) and no money moves twice.

## Seed data

Story orders `ORD-10001` to `ORD-10012` are fixed cases that tests and evals rely on (see the
comments in `src/store_api/seed.py`). Filler orders from `ORD-10101` are generated with a fixed
random seed, so every reset gives the same store. Only dates move, relative to today.

| Order | Situation |
|---|---|
| ORD-10001 | Delivered, nothing wrong |
| ORD-10002 | In transit, arriving tomorrow |
| ORD-10003 | Paid, not shipped: address change allowed |
| ORD-10004 | Out for delivery: address change refused |
| ORD-10005 | Cancelled, fully refunded |
| ORD-10006 | Delivered, returned, fully refunded |
| ORD-10007 | Delivered, partly refunded |
| ORD-10008 | Parcel arrived damaged, no refund yet |
| ORD-10009 | Lost by the carrier |
| ORD-10010 | Card declined, waiting for payment |
| ORD-10011 | Over Rs 2,000: a refund needs human approval |
| ORD-10012 | Cash on delivery, not shipped: nothing paid yet |

Two customers are both named Priya Nair (ORD-10009 and ORD-10010), to test identity checks.

## Tests

`uv run pytest` runs every test against a real Postgres database, `store_test`, created and
seeded automatically next to the dev `store` database (which the tests never touch). Postgres
must be running (`docker compose up -d`).

- Each test runs inside a transaction that is rolled back afterwards, so every test starts from
  the seed data. Seed dates come from a fixed `FIXED_NOW` (2026-01-15 12:00 UTC), so tests can
  assert exact dates.
- `tests/test_races.py` fires simultaneous requests from several threads, each with its own
  connection, to prove refunds and cancels can't double-pay. These tests really commit and
  re-seed the test database afterwards.

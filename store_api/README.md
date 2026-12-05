# store_api

The mock online store. It owns its own `store` database and plays an outside system: the
support backend never reads its tables, only its HTTP API (Step 1.2).

```bash
uv sync               # install dependencies from uv.lock
uv run store-reset    # create the store database if needed, rebuild the tables, load seed data
uv run ruff check src && uv run ruff format src   # lint and format
uv run mypy src       # type-check (strict)
```

Needs Postgres from the repo's Docker Compose (`docker compose up -d`). The connection comes from
`STORE_DATABASE_URL` in the repo's `.env`.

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

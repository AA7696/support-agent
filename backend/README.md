# backend

The support backend: one Python package, `support_agent`, with two entry points that share
the same settings, models and database code (D-015).

```bash
uv sync                  # install dependencies from uv.lock
uv run support-api       # HTTP API on http://127.0.0.1:8002 (docs at /docs)
uv run support-worker    # worker process (a startup check until Step 5.1)
uv run pytest            # tests + coverage (uses a separate support_agent_test database)
uv run ruff check support_agent tests && uv run ruff format support_agent tests
uv run mypy support_agent tests
```

Needs Postgres from the repo's Docker Compose (`docker compose up -d`). Settings come from
environment variables or the repo's `.env` (see `.env.example`).

## Layout

| Path | What it holds |
|---|---|
| `support_agent/config.py` | Settings from the environment; nothing secret has a default |
| `support_agent/db/base.py` | Base class, UUID / timestamp / tenant mixins |
| `support_agent/db/models.py` | tenants, users, customers, conversations, messages, agent_runs, tool_calls |
| `support_agent/db/tenancy.py` | The tenant filter: every query is limited to the session's tenant |
| `support_agent/db/session.py` | Async engine; `tenant_session()` and `all_tenants_session()` |
| `support_agent/api/` | FastAPI app, health checks (`/health/live`, `/health/ready`) |
| `support_agent/worker/` | Worker entry point |

## Tenants

Every table except `tenants` has a `tenant_id`. Open sessions only through
`tenant_session(tenant_id)`: its queries see only that tenant's rows (joins, relationship
loads, bulk updates and deletes included), new rows get the tenant stamped on them, and
writing another tenant's rows raises `TenantError`. A session with no tenant can't touch
tenant tables. `all_tenants_session()` is only for login lookups and admin scripts.
Raw SQL (`text(...)`) bypasses the filter: don't use it on tenant tables.

## Windows note

psycopg's async mode can't use Windows' default Proactor event loop, so the api, the worker
and the tests run on `asyncio.SelectorEventLoop` (already the default on Linux).

The database schema is not created yet in the dev database: Step 2.2 adds Alembic
migrations. Until then only the tests create tables (in `support_agent_test`).

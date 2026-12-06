# backend

The support backend: one Python package, `support_agent`, with two entry points that share
the same settings, models and database code (D-015).

```bash
uv sync                  # install dependencies from uv.lock
uv run alembic upgrade head   # create / update the database schema (run after every pull)
uv run support-api       # HTTP API on http://127.0.0.1:8002 (docs at /docs)
uv run support-worker    # worker process (a startup check until Step 5.1)
uv run pytest            # tests + coverage (uses a separate support_agent_test database)
uv run ruff check . && uv run ruff format .
uv run mypy support_agent tests migrations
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
| `alembic.ini`, `migrations/` | Alembic: the only way the schema is created or changed |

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

## Migrations

The schema is created and changed only by Alembic migrations in `migrations/versions/`,
never by `create_all`. The database URL comes from `DATABASE_URL`, like the app's.

```bash
uv run alembic upgrade head                                # apply everything new
uv run alembic current                                     # which revision the database is on
uv run alembic history                                     # every revision, oldest last
uv run alembic downgrade -1                                # undo the latest one
uv run alembic revision --autogenerate -m "add x to y"     # draft a migration from model changes
uv run alembic check                                       # do models and migrations agree?
uv run alembic upgrade head --sql                          # print the SQL, run nothing
```

Changing a table: edit the model, run `revision --autogenerate`, **read and fix the
generated file** (it can't see renames, data changes or Python-side defaults), then
`upgrade head`. Data migrations describe their tables with `sa.table(...)` and never import
the models. Never edit a migration that has already run anywhere else; add a new one.

The revisions so far: enable pgvector, the seven tables, and the version 1 tenant
(`demo-store`, fixed id `d90c35a4-fae9-4cbb-9aaf-8344b55319f1`).

The tests build their schema with these migrations too: `support_agent_test` for the
normal tests, `support_agent_migrations_test` for the up/down tests in
`tests/test_migrations.py`.

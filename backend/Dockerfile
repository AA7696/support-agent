# The backend image (Step 9.3a, D-050): one image for the api and the worker (D-015).
# The api is the default command; the worker's task runs `support-worker` instead, and
# one-off tasks run `alembic upgrade head` or `support-create-user`.
#
#   docker build -t support-agent/backend backend

# --- Build: install the locked dependencies into /app/.venv ------------------------------
FROM python:3.13-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.10.0 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first, in their own layer: rebuilt only when the lock file changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY README.md alembic.ini ./
COPY migrations ./migrations
COPY support_agent ./support_agent
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- Run: just Python, the virtual environment and the code -------------------------------
FROM python:3.13-slim

# Amazon's RDS certificate authorities, so the database URL can use sslmode=verify-full:
# encrypted, and checked to be the real RDS (D-050).
ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /etc/ssl/rds-global-bundle.pem

RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=build --chown=app:app /app /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    API_HOST=0.0.0.0 \
    API_PORT=8002

USER app
EXPOSE 8002
CMD ["support-api"]

# The store-api image (Step 9.3a, D-050): the mock shop's API. The default command
# serves it; a one-off task runs `store-reset` to create and seed its database.
#
#   docker build -t support-agent/store-api store_api

FROM python:3.13-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.10.0 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim

ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /etc/ssl/rds-global-bundle.pem

RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=build --chown=app:app /app /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

USER app
EXPOSE 8001
# `store-api` (the script) listens on 127.0.0.1 only, which a container can't be reached
# on; uvicorn directly, on every interface.
CMD ["uvicorn", "store_api.app:app", "--host", "0.0.0.0", "--port", "8001"]

"""The store's HTTP API: `uv run store-api`, docs at http://127.0.0.1:8001/docs."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from store_api.config import settings
from store_api.errors import register_error_handlers
from store_api.routes import products_router, router


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Fail at startup, not on the first request, if the token is missing.
    if settings.store_api_token is None:
        raise RuntimeError("STORE_API_TOKEN is not set. Add it to .env (see .env.example).")
    yield


def create_app() -> FastAPI:
    """Build the app. A function rather than a module-level object, so tests can
    make a fresh app with different settings."""
    app = FastAPI(
        title="Store API",
        version="1.0.0",
        description="Mock online store used by the support agents. Every endpoint except "
        "/health needs `Authorization: Bearer <STORE_API_TOKEN>`.",
        lifespan=lifespan,
    )
    register_error_handlers(app)

    @app.get("/health", tags=["health"])
    def health() -> dict[str, str]:
        """Liveness check for Docker and the load balancer. No token needed."""
        return {"status": "ok"}

    app.include_router(router)
    app.include_router(products_router)
    return app


app = create_app()


def main() -> None:
    uvicorn.run("store_api.app:app", host="127.0.0.1", port=settings.store_api_port)

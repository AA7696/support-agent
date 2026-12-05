"""The support backend's HTTP API: `uv run support-api`, docs at http://127.0.0.1:8002/docs."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from support_agent.api import health
from support_agent.config import settings
from support_agent.db.session import engine


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await engine.dispose()  # close pooled connections cleanly on shutdown


def create_app() -> FastAPI:
    app = FastAPI(title="Support Agent API", version="0.1.0", lifespan=lifespan)
    app.include_router(health.router)
    return app


app = create_app()


def main() -> None:
    uvicorn.run(
        "support_agent.api.app:app",
        host=settings.api_host,
        port=settings.api_port,
        # psycopg's async mode can't use Windows' default Proactor loop. The Selector loop
        # works everywhere (and is already the default on Linux).
        loop="asyncio:SelectorEventLoop",
    )

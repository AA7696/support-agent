"""The support backend's HTTP API: `uv run support-api`, docs at http://127.0.0.1:8002/docs."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from support_agent.api import (
    approvals,
    auth,
    conversations,
    handling,
    health,
    messages,
    public_conversations,
)
from support_agent.api.deps import jwt_secret
from support_agent.api.errors import register_error_handlers
from support_agent.checkpoints import open_checkpointer
from support_agent.config import settings
from support_agent.db.session import engine
from support_agent.events import READ_TIMEOUT, RedisEvents


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Refuse to start without a proper signing secret, rather than fail on the first login.
    jwt_secret()
    # The agent runs' saved state, read by GET /conversations/{id}/steps (Step 5.2).
    # The live-update streams, read by GET /conversations/{id}/events (Step 5.3). Its socket
    # timeout outlasts the XREADs that wait for news.
    events = RedisEvents.from_settings(socket_timeout=READ_TIMEOUT)
    try:
        async with open_checkpointer(max_size=2) as saver:
            app.state.checkpointer = saver
            app.state.events = events
            yield
    finally:
        await events.aclose()
    await engine.dispose()  # close pooled connections cleanly on shutdown


def create_app() -> FastAPI:
    app = FastAPI(title="Support Agent API", version="0.1.0", lifespan=lifespan)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(conversations.router)
    app.include_router(messages.router)
    app.include_router(public_conversations.router)
    app.include_router(approvals.router)
    app.include_router(handling.router)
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

"""Health checks for Docker and the AWS load balancer (Phase 9).

- /health/live: is the process up? No dependencies, so a database blip never makes the
  load balancer kill every container at once.
- /health/ready: can it serve requests? Checks the database; 503 if it can't.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from support_agent.api.deps import get_engine
from support_agent.db.health import database_is_reachable

router = APIRouter(prefix="/health", tags=["health"])


class Liveness(BaseModel):
    status: Literal["ok"]


class Readiness(BaseModel):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unreachable"]


@router.get("/live")
async def live() -> Liveness:
    return Liveness(status="ok")


@router.get(
    "/ready",
    responses={503: {"model": Readiness, "description": "A dependency is down"}},
)
async def ready(
    response: Response, engine: Annotated[AsyncEngine, Depends(get_engine)]
) -> Readiness:
    if await database_is_reachable(engine):
        return Readiness(status="ok", database="ok")
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return Readiness(status="unavailable", database="unreachable")

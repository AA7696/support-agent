"""One error shape for every failure: {"error": {"code": ..., "message": ...}}.

`code` is stable and machine-readable, so agents can branch on it.
`message` is for people and may change.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


class StoreError(Exception):
    """A failure the caller should see. Services raise it; a handler turns it into JSON."""

    status_code = 400

    def __init__(self, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.headers = headers


class Unauthorized(StoreError):
    status_code = 401


class NotFound(StoreError):
    status_code = 404


class Conflict(StoreError):
    """The request is valid, but the order's current state doesn't allow it."""

    status_code = 409


def error_body(code: str, message: str, **extra: object) -> dict[str, object]:
    return {"error": {"code": code, "message": message, **extra}}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StoreError)
    async def store_error(_: Request, exc: StoreError) -> JSONResponse:
        return JSONResponse(
            error_body(exc.code, exc.message), status_code=exc.status_code, headers=exc.headers
        )

    # FastAPI's own 422 for malformed requests, reshaped to match the rest.
    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"field": ".".join(str(p) for p in e["loc"][1:]), "problem": e["msg"]}
            for e in exc.errors()
        ]
        return JSONResponse(
            error_body("invalid_request", "The request is malformed", details=details),
            status_code=422,
        )

    # Anything unexpected: log the real error here, tell the caller nothing internal.
    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            error_body("internal_error", "Something went wrong in the store"), status_code=500
        )

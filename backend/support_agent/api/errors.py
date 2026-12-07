"""One error shape for every failure, as in store_api: {"error": {"code": ..., "message": ...}}.

`code` is stable and machine-readable (the dashboard branches on it); `message` is for
people and may change.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


class ApiError(Exception):
    status_code = 400

    def __init__(self, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.headers = headers


class NotAuthenticated(ApiError):
    """401: we don't know who you are (no token, bad token, account gone)."""

    status_code = 401

    def __init__(self, code: str = "not_authenticated", message: str = "Log in first"):
        # The standard header telling clients which kind of credentials to send.
        super().__init__(code, message, headers={"WWW-Authenticate": "Bearer"})


class Forbidden(ApiError):
    """403: we know who you are, and your role doesn't allow this."""

    status_code = 403


class NotFound(ApiError):
    status_code = 404


class Conflict(ApiError):
    """409: the request clashes with the current state, e.g. deciding twice."""

    status_code = 409


class Unprocessable(ApiError):
    """422: well formed, but not allowed for this record (e.g. an edit that raises a refund)."""

    status_code = 422


class ServiceUnavailable(ApiError):
    """503: a service we depend on (the job queue) didn't answer. Worth retrying later."""

    status_code = 503


def error_body(code: str, message: str, **extra: object) -> dict[str, object]:
    return {"error": {"code": code, "message": message, **extra}}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            error_body(exc.code, exc.message), status_code=exc.status_code, headers=exc.headers
        )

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

    # FastAPI's own errors, e.g. 404 for an unknown path or 405 for a wrong method.
    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return JSONResponse(
            error_body(code, str(exc.detail)), status_code=exc.status_code, headers=exc.headers
        )

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(error_body("internal_error", "Something went wrong"), status_code=500)

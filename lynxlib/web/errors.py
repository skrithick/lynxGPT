"""One JSON error shape for every failure: {"error": {"code", "message", "details"?}}."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from lynxlib.core.errors import LLMCallError, LynxError, TooManyRequests
from lynxlib.core.log import get_logger

log = get_logger("web")

_HTTP_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "too_large",
    422: "invalid",
    429: "rate_limited",
}


def error_response(
    status: int, code: str, message: str, details: Any = None, headers: Any = None
) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


# The provider's own words can name the project behind the key; the log and the CLI keep them.
_LLM_UNAVAILABLE = "The language model is unavailable; try again later"


async def _lynx(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, LynxError)
    headers: dict[str, str] | None = None
    if isinstance(exc, TooManyRequests):
        headers = {"Retry-After": str(exc.retry_after)}
    message = _LLM_UNAVAILABLE if isinstance(exc, LLMCallError) else exc.message
    return error_response(exc.http_status, exc.code, message, headers=headers)


async def _http(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code = _HTTP_CODES.get(exc.status_code, "http_error")
    return error_response(exc.status_code, code, str(exc.detail), headers=exc.headers)


async def _validation(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    details = [
        {"loc": list(e["loc"]), "message": e["msg"], "type": e["type"]} for e in exc.errors()
    ]
    return error_response(422, "invalid", "request validation failed", details)


async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    log.error("api.unhandled", "Unhandled error", path=request.url.path, error=repr(exc))
    return error_response(500, "internal", "internal server error")


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(LynxError, _lynx)
    app.add_exception_handler(StarletteHTTPException, _http)
    app.add_exception_handler(RequestValidationError, _validation)
    app.add_exception_handler(Exception, _unhandled)

"""One error envelope for every failure of the service (S4-05).

Every error body is `{"error": {"code", "message", "details"}, "trace_id"}`, with the
`X-Trace-Id` header, so a client can always quote the trace of a failed request:
- `ApiError`: what the routes raise on purpose (401, 422, 503), with an optional `Retry-After`;
- a request that does not match its schema: 422 `invalid_request`, with Pydantic's errors in
  `details` (location, message and type only: never the input, which may hold personal data);
- Starlette's own HTTP errors (404 for an unknown path, 405 for a wrong method);
- Redis down or failing (S4-07): 503 `state_unavailable` with `Retry-After`, logged on the server;
- anything else: 500 `internal_error`, logged on the server with its traceback. The client gets
  the envelope only, never the traceback or Starlette's plain-text page.

S4-17: every envelope counts its code in `fd_api_errors_total` (service.metrics), through the
app's `state.metrics`.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("factory_docs.service")

TRACE_HEADER = "X-Trace-Id"
HTTP_CODES = {404: "not_found", 405: "method_not_allowed"}
INTERNAL_MESSAGE = "Something went wrong on our side; quote the trace_id."
STATE_MESSAGE = "The session and memory store is unavailable; try again later."


class ApiError(Exception):
    """A failure the service reports on purpose: status, a stable code and a short message."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: list | None = None,
        retry_after_s: int | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.retry_after_s = retry_after_s


def trace_id_of(request: Request) -> str | None:
    """The request's trace ID, set by the middleware in factory_docs.service.app."""
    return getattr(request.state, "trace_id", None)


def error_response(
    request: Request,
    status: int,
    code: str,
    message: str,
    details: list | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    trace_id = trace_id_of(request)
    metrics = getattr(request.app.state, "metrics", None)  # S4-17 (service.metrics)
    if metrics is not None:
        metrics.api_error(code)
    body = {
        "error": {"code": code, "message": message, "details": details},
        "trace_id": trace_id,
    }
    headers = dict(headers or {})
    if trace_id:
        headers[TRACE_HEADER] = trace_id  # the 500 handler runs outside the middleware
    return JSONResponse(body, status_code=status, headers=headers)


def validation_details(errors) -> list[dict]:
    """Location, message and type of each schema error; the input itself is left out."""
    return [
        {"loc": list(e.get("loc", ())), "msg": e.get("msg"), "type": e.get("type")} for e in errors
    ]


async def api_error(request: Request, exc: ApiError) -> JSONResponse:
    headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s else None
    return error_response(request, exc.status, exc.code, exc.message, exc.details, headers)


async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    return error_response(
        request,
        422,
        "invalid_request",
        "The request does not match the schema; see details.",
        validation_details(exc.errors()),
    )


async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = HTTP_CODES.get(exc.status_code, f"http_{exc.status_code}")
    return error_response(request, exc.status_code, code, str(exc.detail), headers=exc.headers)


async def state_unavailable(request: Request, exc: RedisError) -> JSONResponse:
    log.error("Redis failed, trace_id=%s: %r", trace_id_of(request), exc)
    retry = str(request.app.state.services.config.api.retry_after_s)
    return error_response(
        request, 503, "state_unavailable", STATE_MESSAGE, headers={"Retry-After": retry}
    )


async def internal_error(request: Request, exc: Exception) -> JSONResponse:
    log.error(
        "unhandled error, trace_id=%s",
        trace_id_of(request),
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return error_response(request, 500, "internal_error", INTERNAL_MESSAGE)


def add_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, api_error)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(StarletteHTTPException, http_error)
    app.add_exception_handler(RedisError, state_unavailable)
    app.add_exception_handler(Exception, internal_error)

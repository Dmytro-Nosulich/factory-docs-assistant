"""The FastAPI app over the stage 3 agent (S4-05).

`make serve` runs `uvicorn factory_docs.service.app:create_app --factory`, so nothing is loaded
at import time. `create_app` reads config.toml and the API keys (cheap); the lifespan opens the
heavy parts once for the whole process (decision 32): the async model client (one
`httpx.AsyncClient`) and the retriever (the embedding and reranker models load in a worker
thread, so the event loop is not blocked meanwhile). It also reads what results/service/ has cost
so far, for the stage 4 guard (decision 42). Every request then shares them.

Routes:
- `POST /v1/ask` (X-API-Key): one agent request, `agent_request.ask_agent` as `make agent` runs
  it, with the key's groups, no ticket writes (the `AlwaysNo` policy until S4-07 adds `defer`), a
  memory dir per key under `[api] memory_dir`, and a trace in `[api] traces_dir` named after the
  request's trace ID. The reply carries the output checks (service.output_checks, S4-06);
- `POST /v1/ask/stream` (X-API-Key, S4-06): the same request, answered as server-sent events
  (`step`, `tool`, `token`, then one `done` or `error`; service.streaming). The checks before
  the agent runs (key, schema, length, guard, index) are still plain HTTP errors; after the 200
  a failure is an `error` event with the same envelope. A client that disconnects cancels the
  request, and a small trace of what it did and cost is saved;
- `GET /healthz`: the process is up (no checks);
- `GET /readyz`: the lifespan finished, the index is open, the registry file exists, the model key
  is set and the guard is not reached; 503 with each check when one fails. No model call.

Every response carries `X-Trace-Id` (decision 36); a failure is the envelope of
factory_docs.service.errors. A model failure is not raised by the agent loop: the run ends with
`stop_reason = "model_error"`, and the route turns that into 503 `model_unavailable` with
`Retry-After` (decision 40 adds a fallback model before that point, S4-15).

The model client, the retriever and the MCP server start are FastAPI dependencies, so tests
replace them with `app.dependency_overrides` (a scripted model, no network). Local Qdrant locks
its folder, so one process serves the index: run one uvicorn worker until S4-11 adds the Qdrant
server (decision 34).
"""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from factory_docs.agent import AgentRun, Limits, logs_under, save_trace, spent_in
from factory_docs.agent_request import RequestOptions, ask_agent, mcp_connection
from factory_docs.clients import make_async_client
from factory_docs.config import ROOT, Config, load_config, load_env
from factory_docs.mcp_client import McpStartError
from factory_docs.retriever import IndexNotReady, Retriever, open_retriever
from factory_docs.review_tickets import AlwaysNo
from factory_docs.service.auth import ENV_NAME, Caller, KeyRing, parse_api_keys, require_key
from factory_docs.service.errors import (
    INTERNAL_MESSAGE,
    TRACE_HEADER,
    ApiError,
    add_error_handlers,
)
from factory_docs.service.output_checks import output_checks
from factory_docs.service.schemas import (
    AskRequest,
    AskResponse,
    ErrorBody,
    ErrorDetail,
    Health,
    StreamError,
)
from factory_docs.service.streaming import SSE_HEADERS, Tally, event_stream

log = logging.getLogger("factory_docs.service")

ConnectMcp = Callable[[Config, Sequence[str]], AbstractAsyncContextManager]


@dataclass
class Services:
    """What every request shares: config and keys from `create_app`, the rest from the lifespan.
    spent_usd: what results/service/ cost at startup plus every request since (the stage 4
    guard). A single process: S4-09 moves spending into Redis for the API and the worker."""

    config: Config
    keys: KeyRing
    client: object | None = None
    retriever: Retriever | None = None
    index_error: str | None = None
    ready: bool = False
    spent_usd: float = 0.0

    def path(self, value: str) -> Path:
        """An `[api]` path from the repo root (an absolute path stays as it is)."""
        return ROOT / value


class TraceIdMiddleware:
    """Gives every HTTP request a trace ID (`request.state.trace_id`) and puts it in the
    `X-Trace-Id` header of the response. Plain ASGI, so a streamed response passes through."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        trace_id = uuid4().hex
        scope.setdefault("state", {})["trace_id"] = trace_id

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if TRACE_HEADER not in headers:
                    headers.append(TRACE_HEADER, trace_id)
            await send(message)

        await self.app(scope, receive, send_with_id)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    services: Services = app.state.services
    config = services.config
    async with AsyncExitStack() as stack:
        services.client = await stack.enter_async_context(
            make_async_client(config.agent.model, config)
        )
        try:
            services.retriever = await asyncio.to_thread(
                stack.enter_context, open_retriever(config)
            )
        except IndexNotReady as e:  # the service starts; /readyz and /v1/ask say why
            services.index_error = str(e)
            log.warning("index not ready: %s", e)
        results = services.path(config.api.results_dir)
        services.spent_usd = await asyncio.to_thread(lambda: spent_in(logs_under(results)))
        services.ready = True
        try:
            yield
        finally:
            services.ready = False
    services.client = None
    services.retriever = None


def get_services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]


def get_model_client(services: ServicesDep):
    """The async model client opened in the lifespan; tests override it."""
    if services.client is None:
        raise ApiError(503, "not_ready", "The service is starting; try again shortly.", None, 5)
    return services.client


def get_retriever(services: ServicesDep) -> Retriever | None:
    """The shared retriever opened in the lifespan; tests override it."""
    if services.retriever is None:
        message = "The search index is not ready; the operator must run `make index`."
        raise ApiError(503, "index_not_ready", message)
    return services.retriever


def get_mcp_connect() -> ConnectMcp:
    """How a request starts our MCP server (the SDS registry); tests override it."""
    return mcp_connection


def create_app(config: Config | None = None, api_keys: dict[str, str] | None = None) -> FastAPI:
    """The app. config: default config.toml. api_keys: name: secret; default `API_KEYS` from the
    environment or .env (a test passes its own, so .env is not read)."""
    config = config or load_config()
    if api_keys is None:
        load_env()
        api_keys = parse_api_keys(os.environ.get(ENV_NAME, ""), config)
    app = FastAPI(
        title="Factory docs assistant",
        version="0.4.0",
        lifespan=lifespan,
        responses={
            401: {"model": ErrorBody},
            422: {"model": ErrorBody},
            500: {"model": ErrorBody},
            503: {"model": ErrorBody},
        },
    )
    app.state.services = Services(config, KeyRing(api_keys))
    app.add_middleware(TraceIdMiddleware)
    add_error_handlers(app)
    add_routes(app)
    return app


def add_routes(app: FastAPI) -> None:
    @app.get("/healthz", response_model=Health)
    async def healthz() -> Health:
        return Health(status="ok")

    @app.get("/readyz", response_model=Health, responses={503: {"model": Health}})
    async def readyz(services: ServicesDep):
        config = services.config
        checks = {
            "started": services.ready,
            "index": services.retriever is not None,
            "registry": services.path(config.registry.database).exists(),
            "model_key": bool(os.environ.get("OPENROUTER_API_KEY")),
            "budget": services.spent_usd < config.api.stop_at_usd,
        }
        ok = all(checks.values())
        body = Health(status="ok" if ok else "not_ready", checks=checks)
        return JSONResponse(body.model_dump(), status_code=200 if ok else 503)

    @app.post("/v1/ask", response_model=AskResponse)
    async def ask(
        body: AskRequest,
        request: Request,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        client: Annotated[object, Depends(get_model_client)],
        retriever: Annotated[Retriever | None, Depends(get_retriever)],
        connect: Annotated[ConnectMcp, Depends(get_mcp_connect)],
    ) -> AskResponse:
        config = services.config
        trace_id = request.state.trace_id
        check_request(body, services)
        opts = request_options(services, caller, trace_id)
        try:
            result = await ask_agent(body.question, config, client, retriever, opts, connect)
        except McpStartError as e:
            raise mcp_error(e, config, trace_id) from e
        run = result.run
        services.spent_usd += run.cost_usd
        if (error := run_error(run, config, trace_id)) is not None:
            raise error
        return answer_of(run, trace_id)

    @app.post(
        "/v1/ask/stream",
        response_class=StreamingResponse,
        responses={
            200: {
                "description": (
                    "Server-sent events: step, tool and token while the agent works, then one "
                    "done (the AskResponse body) or error (the StreamError body)."
                ),
                "content": {"text/event-stream": {"schema": {"type": "string"}}},
            }
        },
    )
    async def ask_stream(
        body: AskRequest,
        request: Request,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        client: Annotated[object, Depends(get_model_client)],
        retriever: Annotated[Retriever | None, Depends(get_retriever)],
        connect: Annotated[ConnectMcp, Depends(get_mcp_connect)],
    ) -> StreamingResponse:
        config = services.config
        trace_id = request.state.trace_id
        check_request(body, services)  # before the 200: these are plain HTTP errors
        opts = request_options(services, caller, trace_id)

        async def run(on_event):
            return await ask_agent(
                body.question, config, client, retriever, opts, connect, on_event
            )

        def finish(result, error: BaseException | None, tally: Tally) -> tuple[str, dict]:
            if error is not None:
                services.spent_usd += tally.cost_usd
                if isinstance(error, McpStartError):
                    api_error = mcp_error(error, config, trace_id)
                else:
                    log.error(
                        "unhandled error in a stream, trace_id=%s",
                        trace_id,
                        exc_info=(type(error), error, error.__traceback__),
                    )
                    save_stopped(services, opts, body.question, trace_id, tally, "internal_error")
                    api_error = ApiError(500, "internal_error", INTERNAL_MESSAGE)
                return "error", error_event(api_error, trace_id)
            run_ = result.run
            services.spent_usd += run_.cost_usd
            if (api_error := run_error(run_, config, trace_id)) is not None:
                return "error", error_event(api_error, trace_id)
            return "done", answer_of(run_, trace_id).model_dump()

        def stopped(tally: Tally) -> None:
            services.spent_usd += tally.cost_usd
            path = save_stopped(services, opts, body.question, trace_id, tally, "cancelled")
            log.warning(
                "client disconnected, request cancelled, trace_id=%s, cost so far $%.6f, %s",
                trace_id,
                tally.cost_usd,
                path.name,
            )

        return StreamingResponse(
            event_stream(run, finish, stopped),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )


def check_request(body: AskRequest, services: Services) -> None:
    """The checks a request passes before the agent runs (the schema has already passed):
    the question's length (`[api] max_question_chars`) and the stage 4 guard."""
    config = services.config
    limit = config.api.max_question_chars
    if len(body.question) > limit:
        detail = {
            "loc": ["body", "question"],
            "msg": f"String should have at most {limit} characters",
            "type": "string_too_long",
        }
        raise ApiError(422, "invalid_request", "The question is too long.", [detail])
    if services.spent_usd >= config.api.stop_at_usd:
        message = "The service has reached its spending limit; the operator must raise it."
        raise ApiError(503, "budget_exhausted", message)


def request_options(services: Services, caller: Caller, trace_id: str) -> RequestOptions:
    """One API request as `ask_agent` runs it: the key's groups, no ticket writes (`AlwaysNo`
    until S4-07 adds `defer`), a memory dir per key, the trace named after the trace ID."""
    config = services.config
    return RequestOptions(
        limits=Limits.from_config(config),
        confirm=AlwaysNo(),
        groups=caller.groups,
        memory_dir=services.path(config.api.memory_dir) / caller.name,
        outbox=services.path(config.api.outbox),
        traces_dir=services.path(config.api.traces_dir),
        trace_name=trace_id,
    )


def mcp_error(error: McpStartError, config: Config, trace_id: str) -> ApiError:
    log.error("MCP server did not start, trace_id=%s: %s", trace_id, error)
    message = "A tool service did not start; try again later."
    return ApiError(503, "tool_unavailable", message, None, config.api.retry_after_s)


def run_error(run: AgentRun, config: Config, trace_id: str) -> ApiError | None:
    """The error a finished run is reported as, or None: a model failure is 503 (decision 40
    adds a fallback model before this point, S4-15)."""
    if run.stop_reason != "model_error":
        return None
    log.warning("model error, trace_id=%s: %s", trace_id, run.trace.get("error"))
    message = "The model service is unavailable; try again later."
    return ApiError(503, "model_unavailable", message, None, config.api.retry_after_s)


def answer_of(run: AgentRun, trace_id: str) -> AskResponse:
    return AskResponse(
        trace_id=trace_id,
        answer=run.answer,
        stop_reason=run.stop_reason,
        partial=run.partial,
        citations=run.citations,
        guardrails=output_checks(run),
        model_calls=run.model_calls,
        tokens=run.tokens,
        cost_usd=round(run.cost_usd, 8),
        elapsed_s=run.elapsed_s,
    )


def error_event(error: ApiError, trace_id: str) -> dict:
    """The data of a stream's `error` event: the same envelope as an HTTP error."""
    body = StreamError(
        error=ErrorDetail(code=error.code, message=error.message, details=error.details),
        trace_id=trace_id,
        retry_after_s=error.retry_after_s,
    )
    return body.model_dump()


def save_stopped(
    services: Services,
    opts: RequestOptions,
    question: str,
    trace_id: str,
    tally: Tally,
    stop_reason: str,
) -> Path:
    """A small trace for a streamed request that did not finish (cancelled by a disconnect, or
    an unexpected error): what its events showed. The stage 4 guard counts its totals.cost_usd
    (agent.record_spent)."""
    config = services.config
    trace = {
        "kind": "agent_trace_stopped",
        "trace_id": trace_id,
        "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "question": question,
        "model": config.agent.model,
        "caller_groups": list(opts.groups or ()),
        "stop_reason": stop_reason,
        "steps": tally.steps,
        "totals": tally.totals(),
        "note": "Built from the stream's events; a model call cut off mid-stream has no usage.",
    }
    return save_trace(trace, opts.traces_dir, trace_id)

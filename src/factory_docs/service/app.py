"""The FastAPI app over the stage 3 agent (S4-05).

`make serve` runs `uvicorn factory_docs.service.app:create_app --factory`, so nothing is loaded
at import time. `create_app` reads config.toml and the API keys (cheap); the lifespan opens the
heavy parts once for the whole process (decision 32): the async model client (one
`httpx.AsyncClient`) and the retriever (the embedding and reranker models load in a worker
thread, so the event loop is not blocked meanwhile). Every request then shares them.

Routes:
- `POST /v1/ask` (X-API-Key): one agent request, `agent_request.ask_agent` as `make agent` runs
  it, with the key's groups and a trace in `[api] traces_dir` named after the request's trace
  ID. The reply carries the output checks (service.output_checks, S4-06). S4-07:
  - memory and sessions live in Redis per API key (service.state). With `session_id` the
    request is a dialog turn, and the session's lock is held for the whole request, so two
    parallel requests in one session run one after the other (the second waits up to
    `[api] session_wait_s`, then gets 409 `session_busy`);
  - `limits` may lower the `[agent]` limits, never raise them (422);
  - a review ticket is deferred (service.actions): the reply lists it in `pending_actions`;
  - S4-08: a request without a session is looked up in the answer cache (service.cache) after
    the checks, so a hit still needs a key and counts against the guard. A hit answers with no
    model call and saves a small `agent_trace_cached`; a miss runs the agent and stores the
    answer when `not_cacheable` allows it. `X-Cache` says hit, miss or bypass (a session turn,
    or the cache is off);
  - S4-09: after the checks and before the cache, the key's rate limit, its daily budget and
    the stage 4 guard are checked in Redis (service.quota): 429 `rate_limited` or
    `daily_budget_exhausted`, or 503 `budget_exhausted`, each with `Retry-After`. A cache hit
    uses a rate slot but costs nothing; the real cost of a run is added once it is done;
- `POST /v1/ask/stream` (X-API-Key, S4-06): the same request, answered as server-sent events
  (`step`, `tool`, `token`, then one `done` or `error`; service.streaming). The checks before
  the agent runs (key, schema, length, limits, budgets, index) are still plain HTTP errors;
  after the 200 a failure is an `error` event with the same envelope. A client that disconnects
  cancels the request, and a small trace of what it did and cost is saved. A cache hit is one
  `done` event;
- `POST /v1/feedback` (S4-07): rate an earlier answer of this key (a session turn or a trace),
  as `make feedback` does; a down rating becomes a correction in the key's long-term memory;
- `GET /v1/actions/{id}`, `POST /v1/actions/{id}/confirm` and `/reject` (S4-07, decision 39):
  the user's decision on a pending review ticket; only confirm writes it;
- `POST /v1/jobs` and `GET /v1/jobs/{id}` (S4-10, decision 35): a batch of questions queued in
  Redis (service.jobs) and answered by the worker process (factory_docs.worker), each as
  `/v1/ask` answers it (`answer_question`); the submission takes one rate slot per question and
  needs no model or index, and the status shows the progress n/N and the results so far;
- `GET /v1/traces/{trace_id}` (S4-16): the saved trace of a request this key made, with its spans
  (404 for another key's or an unknown one; the trace has no chunk text and only masked user
  text);
- `GET /metrics` (S4-17, no API key; keep it internal in a real deployment): the Prometheus
  metrics of the four signals (service.metrics), with the queue, the budgets and the rate
  windows read from Redis at each scrape;
- `GET /healthz`: the process is up (no checks);
- `GET /readyz`: the lifespan finished, the index is open, the registry file exists, the model key
  is set, the guard total in Redis is under its limit and Redis answers a PING; 503 with each
  check when one fails. No model call.

Personal data (S4-12, decision 37): each route masks the user's text right after its checks,
before anything else sees it (factory_docs.pii): the question of `/v1/ask` and the stream, every
question of a job, and a feedback correction. The quota, the cache key, the session, memory, the
ticket request ID, the model, the job record, the logs and every trace then see only masks
such as `[PHONE_1]`; the reply's `guardrails.pii_masked` and the trace's `pii` block give the
counts, never a value. A service trace keeps chunk IDs and lengths, not chunk text (decision 43,
service.traces).

Prompt injection (S4-13, factory_docs.guardrails, service.output_checks):
- the input check runs on the masked question after the rate slot is taken (repeated attacks are
  rate-limited) and before the cache: a match is answered with a refusal from code (200,
  `stop_reason: input_blocked`, `guardrails.blocked`), with no model call, no session turn and
  no cache entry, and a small `agent_trace_blocked`. A job question is checked when the worker
  answers it, and a matching feedback correction is 422 `input_blocked`;
- each agent request gets a fresh canary in its system message, and the model gets a warning
  line after a document result the document check flagged;
- the output checks withhold an answer that holds the canary or a data marker, or a request
  that created a ticket without a confirm, and reject the request's pending tickets. The stream
  never sends the canary in a token (`TokenGuard`).

Every response carries `X-Trace-Id` (decision 36); a failure is the envelope of
factory_docs.service.errors. A model failure is not raised by the agent loop: the run ends with
`stop_reason = "model_error"`.

Model fallback (S4-15, decision 40; factory_docs.fallback): the lifespan opens a second client
for `[fallback] model`, and each request's client switches to it when the primary fails with a
timeout, a network error, 408, 429 or 5xx after its retries (the reply then has `fallback:
true`, and such an answer is never cached). A breaker per process skips the primary for
`[fallback] cooldown_s` after a failure. When the fallback fails too, a request without a
session gets the stale entry of the same question if there is one (service.cache: 200 with
`degraded: true`, a `notice` and `X-Cache: stale`); otherwise the reply is 503
`model_unavailable` with `Retry-After`. `MODEL_FAULTS` and `FALLBACK_FAULTS` inject model faults
into the two clients (factory_docs.model_faults).

Tracing (S4-16, decision 36; factory_docs.tracing): `TraceIdMiddleware` runs every request under
a tracer named after its trace ID, from the first byte in to the last byte out, the stream
included. The stages are spans: here `pii.mask`, `quota.admit`, `guardrails.input`,
`cache.lookup`, `session.lock_wait`, `quota.charge`, `cache.store` and `cache.stale`; in the
agent request, the loop, the tools and the retriever the rest. When the request ends, the spans,
the end-to-end time and the totals per stage are written into its saved trace. The JSON logs
(factory_docs.logs, `logging.json`) carry the same trace ID on every line.

Metrics (S4-17, decision 36; service.metrics): the middleware also counts every request (route
template, method, status, API key name), times it and keeps the requests in flight, and hands
each finished trace to `Metrics.observe_trace`, so the stage times, the model calls, the tools,
the guardrails and the answer's outcome are counted from the trace itself.

The model client, the retriever, Redis and the MCP server start are FastAPI dependencies, so
tests replace them with `app.dependency_overrides` (a scripted model, fakeredis, no network).
A Redis failure is 503 `state_unavailable` with `Retry-After`. Local Qdrant locks
its folder, so one process serves the index: run one uvicorn worker until S4-11 adds the Qdrant
server (decision 34).
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.datastructures import MutableHeaders
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from factory_docs.agent import AgentRun, Limits, Prices, save_trace
from factory_docs.agent_request import RequestOptions, RequestResult, ask_agent, mcp_connection
from factory_docs.clients import make_async_client
from factory_docs.config import ROOT, Config, load_config, load_env
from factory_docs.fallback import Breaker, FallbackSetup, fallback_used, transient_failure
from factory_docs.feedback import (
    FeedbackError,
    TargetNotFound,
    record_feedback,
    trace_target,
    turn_target,
)
from factory_docs.guardrails import (
    DATA_MARKER_TEXT,
    InputVerdict,
    TokenGuard,
    check_input,
    new_canary,
)
from factory_docs.mcp_client import McpStartError
from factory_docs.memory import memory_block
from factory_docs.model_faults import FALLBACK_ENV, PRIMARY_ENV, fault_transport_from_env
from factory_docs.pii import Masked, mask
from factory_docs.retriever import IndexNotReady, Retriever, index_url, open_retriever
from factory_docs.review_tickets import Outbox
from factory_docs.service.actions import ActionStore, DeferredTickets, service_request_id, status_of
from factory_docs.service.auth import ENV_NAME, Caller, KeyRing, parse_api_keys, require_key
from factory_docs.service.cache import (
    AnswerCache,
    cache_basis,
    cache_entry,
    cache_key,
    index_build_id,
    not_cacheable,
    stale_key,
)
from factory_docs.service.errors import (
    INTERNAL_MESSAGE,
    STATE_MESSAGE,
    TRACE_HEADER,
    ApiError,
    add_error_handlers,
)
from factory_docs.service.jobs import JobStore
from factory_docs.service.metrics import NO_KEY, Metrics, model_slugs
from factory_docs.service.output_checks import output_checks, output_hook, pending_warnings
from factory_docs.service.quota import Guard, Quota
from factory_docs.service.schemas import TRACE_ID as TRACE_ID_PATTERN
from factory_docs.service.schemas import (
    ActionResponse,
    AskRequest,
    AskResponse,
    ErrorBody,
    ErrorDetail,
    FeedbackRequest,
    FeedbackResponse,
    FeedbackStored,
    Guardrails,
    Health,
    JobAccepted,
    JobRequest,
    JobResponse,
    JobResult,
    LimitsIn,
    PendingAction,
    StreamError,
)
from factory_docs.service.state import Keys, RedisMemory, SessionLock, open_redis
from factory_docs.service.streaming import SSE_HEADERS, Tally, event_stream, sse
from factory_docs.service.traces import without_chunk_text
from factory_docs.tracing import request_trace, span

log = logging.getLogger("factory_docs.service")

ConnectMcp = Callable[[Config, Sequence[str]], AbstractAsyncContextManager]
PING_TIMEOUT_S = 1.0
CACHE_HEADER = "X-Cache"


@dataclass
class Services:
    """What every request shares: config and keys from `create_app`, the rest from the lifespan.
    index_build: the hash of the opened index's build record (S4-08; None: no cache). clock:
    the time the rate limit and the daily budget go by (S4-09; tests move it). What the service
    has spent is in Redis (service.quota), shared with the worker. fallback: the fallback
    client, its breaker and the injected model faults (S4-15); None: no fallback (tests)."""

    config: Config
    keys: KeyRing
    client: object | None = None
    fallback: FallbackSetup | None = None
    retriever: Retriever | None = None
    redis: Redis | None = None
    index_error: str | None = None
    index_build: str | None = None
    ready: bool = False
    clock: Callable[[], float] = time.time
    metrics: Metrics | None = None  # S4-17: set by create_app

    def path(self, value: str) -> Path:
        """An `[api]` path from the repo root (an absolute path stays as it is)."""
        return ROOT / value


ENDPOINTS = {"/v1/ask": "ask", "/v1/ask/stream": "ask_stream"}  # the metrics' endpoint label
UNMATCHED = "unmatched"  # the route label of a path no route serves (404)


class TraceIdMiddleware:
    """Gives every HTTP request a trace ID (`request.state.trace_id`) and puts it in the
    `X-Trace-Id` header of the response. Plain ASGI, so a streamed response passes through.
    The request runs under its tracer (S4-16), so the spans and the end-to-end time cover the
    whole request, the stream included, and every log line carries the trace ID.

    S4-17: with `metrics`, it also counts the request by its route template (never the raw
    path, so `/v1/jobs/{job_id}` is one label), method, status and API key name, times it to
    the last byte, keeps the requests in flight, and hands the finished trace to
    `Metrics.observe_trace`. An exception that escapes (the 500 handler runs outside this
    middleware) is counted as 500."""

    def __init__(
        self, app: ASGIApp, metrics: Metrics | None = None, routes: Sequence[BaseRoute] = ()
    ):
        self.app = app
        self.metrics = metrics
        self.routes = routes  # the app's route list (filled after the middleware is added)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        trace_id = uuid4().hex
        state = scope.setdefault("state", {})
        state["trace_id"] = trace_id
        metrics = self.metrics
        if metrics is None:
            await self._traced(scope, receive, send, trace_id, None)
            return
        route = self.route_of(scope)
        status = {"code": 500}

        async def send_counted(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        def observe(trace: dict) -> None:
            metrics.observe_trace(trace, ENDPOINTS.get(route))

        started = time.perf_counter()
        in_flight = metrics.in_flight.labels(route)
        in_flight.inc()
        try:
            await self._traced(scope, receive, send_counted, trace_id, observe)
        finally:
            in_flight.dec()
            key = state.get("caller") or NO_KEY
            seconds = time.perf_counter() - started
            metrics.http_request(route, scope["method"], status["code"], key, seconds)

    async def _traced(self, scope, receive, send, trace_id, on_finish) -> None:
        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if TRACE_HEADER not in headers:
                    headers.append(TRACE_HEADER, trace_id)
            await send(message)

        with request_trace(trace_id, on_finish=on_finish):
            await self.app(scope, receive, send_with_id)

    def route_of(self, scope: Scope) -> str:
        """The template of the route that serves this path (a method mismatch included)."""
        partial = None
        for route in self.routes:
            match, _ = route.matches(scope)
            if match == Match.FULL:
                return getattr(route, "path", UNMATCHED)
            if match == Match.PARTIAL and partial is None:
                partial = getattr(route, "path", None)
        return partial or UNMATCHED


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    services: Services = app.state.services
    config = services.config
    async with AsyncExitStack() as stack:
        services.client, services.fallback = await open_model_clients(
            stack, config, services.metrics
        )
        try:
            services.retriever = await asyncio.to_thread(
                stack.enter_context, open_retriever(config, url=index_url(config))
            )
        except IndexNotReady as e:  # the service starts; /readyz and /v1/ask say why
            services.index_error = str(e)
            log.warning("index not ready: %s", e)
        else:
            services.index_build = await asyncio.to_thread(index_build_id, config)
        services.redis = open_redis(config)  # connects on first use; /readyz pings it
        stack.push_async_callback(services.redis.aclose)
        services.ready = True
        try:
            yield
        finally:
            services.ready = False
    services.client = None
    services.fallback = None
    services.retriever = None
    services.index_build = None
    services.redis = None


async def open_model_clients(
    stack: AsyncExitStack, config: Config, metrics: Metrics | None = None
) -> tuple[object, FallbackSetup]:
    """The primary and the fallback client (S4-15), each with its injected model faults when
    MODEL_FAULTS / FALLBACK_FAULTS are set, closed with the stack. Shared by the lifespan and the
    worker. A bad fault value raises ValueError, so the process does not start with a typo.
    metrics (S4-17): each client reports its failed attempts to it."""
    primary_faults = fault_transport_from_env(PRIMARY_ENV)
    fallback_faults = fault_transport_from_env(FALLBACK_ENV)

    def hook(model_key: str):
        return metrics.attempt_error(model_key) if metrics is not None else None

    primary = await stack.enter_async_context(
        make_async_client(
            config.agent.model,
            config,
            transport=primary_faults,
            on_attempt_error=hook(config.agent.model),
        )
    )
    described = tuple(primary_faults.describe()) if primary_faults else ()
    if described:
        log.warning(
            "%s=%s: model faults injected into %s",
            PRIMARY_ENV,
            ",".join(described),
            config.agent.model,
        )
    key = config.fallback.model
    if not key:
        if fallback_faults:
            log.warning("%s is set, but [fallback] model is empty: ignored", FALLBACK_ENV)
        return primary, FallbackSetup(client=None, primary_faults=described)
    fallback = await stack.enter_async_context(
        make_async_client(key, config, transport=fallback_faults, on_attempt_error=hook(key))
    )
    fb_described = tuple(fallback_faults.describe()) if fallback_faults else ()
    if fb_described:
        log.warning(
            "%s=%s: model faults injected into %s", FALLBACK_ENV, ",".join(fb_described), key
        )
    model = config.models[key]
    setup = FallbackSetup(
        client=fallback,
        model_key=key,
        slug=model.slug,
        prices=Prices.of(model),
        breaker=Breaker(config.fallback.cooldown_s),
        primary_faults=described,
        fallback_faults=fb_described,
    )
    return primary, setup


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


def get_redis(services: ServicesDep) -> Redis:
    """The Redis client opened in the lifespan (S4-07); tests override it with fakeredis."""
    if services.redis is None:
        raise ApiError(503, "not_ready", "The service is starting; try again shortly.", None, 5)
    return services.redis


RedisDep = Annotated[Redis, Depends(get_redis)]


def get_mcp_connect() -> ConnectMcp:
    """How a request starts our MCP server (the SDS registry); tests override it."""
    return mcp_connection


def create_app(config: Config | None = None, api_keys: dict[str, str] | None = None) -> FastAPI:
    """The app. config: default config.toml. api_keys: name: secret; default `API_KEYS` from the
    environment or .env (a test passes its own, so .env is not read)."""
    config = service_config(config or load_config())
    if api_keys is None:
        load_env()
        api_keys = parse_api_keys(os.environ.get(ENV_NAME, ""), config)
    app = FastAPI(
        title="Factory docs assistant",
        version="0.4.0",
        lifespan=lifespan,
        responses={
            401: {"model": ErrorBody},
            404: {"model": ErrorBody},
            409: {"model": ErrorBody},
            422: {"model": ErrorBody},
            429: {"model": ErrorBody},
            500: {"model": ErrorBody},
            503: {"model": ErrorBody},
        },
    )
    metrics = Metrics(models=model_slugs(config))  # S4-17: a registry of the app's own
    metrics.init_series(config, ENDPOINTS.values())
    app.state.services = Services(config, KeyRing(api_keys), metrics=metrics)
    app.state.metrics = metrics  # for the error handlers (service.errors)
    app.add_middleware(TraceIdMiddleware, metrics=metrics, routes=app.router.routes)
    add_error_handlers(app)
    add_routes(app)
    return app


def service_config(config: Config) -> Config:
    """The config the service runs with: the ticket tool described by `[api]
    create_review_ticket` (v2 has `pending_confirmation`; the CLI keeps `[tools]`)."""
    version = config.api.create_review_ticket
    if config.tools.create_review_ticket == version:
        return config
    tools = config.tools.model_copy(update={"create_review_ticket": version})
    return config.model_copy(update={"tools": tools})


def add_routes(app: FastAPI) -> None:
    @app.get("/healthz", response_model=Health)
    async def healthz() -> Health:
        return Health(status="ok")

    @app.get("/metrics", include_in_schema=False)
    async def metrics(services: ServicesDep, request: Request) -> Response:
        """Prometheus metrics (S4-17). No API key: Prometheus scrapes it over the internal
        network, and a real deployment keeps the route internal. It holds API key names,
        counts, times and spend, never user text, a trace ID or a secret."""
        registry = services.metrics
        if registry is None:  # create_app always sets one
            raise ApiError(503, "not_ready", "The service is starting; try again shortly.", None, 5)
        redis = get_override(request, get_redis, services.redis)
        breaker = services.fallback.breaker if services.fallback is not None else None
        await registry.refresh_state(
            redis,
            services.config,
            services.clock(),
            breaker.is_open() if breaker is not None else None,
        )
        body = await asyncio.to_thread(generate_latest, registry.registry)
        return Response(body, media_type=CONTENT_TYPE_LATEST)

    @app.get("/readyz", response_model=Health, responses={503: {"model": Health}})
    async def readyz(services: ServicesDep, request: Request):
        config = services.config
        redis = get_override(request, get_redis, services.redis)
        redis_ok = await redis_up(redis)
        checks = {
            "started": services.ready,
            "index": services.retriever is not None,
            "registry": services.path(config.registry.database).exists(),
            "model_key": bool(os.environ.get("OPENROUTER_API_KEY")),
            "budget": redis_ok and await under_guard(services, redis),
            "redis": redis_ok,
        }
        ok = all(checks.values())
        body = Health(status="ok" if ok else "not_ready", checks=checks)
        return JSONResponse(body.model_dump(), status_code=200 if ok else 503)

    @app.post("/v1/ask", response_model=AskResponse)
    async def ask(
        body: AskRequest,
        request: Request,
        response: Response,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        client: Annotated[object, Depends(get_model_client)],
        retriever: Annotated[Retriever | None, Depends(get_retriever)],
        redis: RedisDep,
        connect: Annotated[ConnectMcp, Depends(get_mcp_connect)],
    ) -> AskResponse:
        trace_id = request.state.trace_id
        started = time.perf_counter()
        check_request(body, services)
        body, pii = mask_question(body, trace_id)  # S4-12: nothing after this sees the original
        quota = quota_for(services, redis, caller)
        await quota.admit()
        answer, cache_status = await answer_question(
            services, caller, body, trace_id, started, quota, client, retriever, redis, connect, pii
        )
        response.headers[CACHE_HEADER] = cache_status
        return answer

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
        redis: RedisDep,
        connect: Annotated[ConnectMcp, Depends(get_mcp_connect)],
    ) -> StreamingResponse:
        config = services.config
        trace_id = request.state.trace_id
        started = time.perf_counter()
        check_request(body, services)  # before the 200: these are plain HTTP errors
        body, pii = mask_question(body, trace_id)  # S4-12: nothing after this sees the original
        quota = quota_for(services, redis, caller)
        await quota.admit()
        if (verdict := input_check(body.question)).blocked:  # S4-13: no model, no cache
            answer = blocked_answer(services, caller, body, trace_id, verdict, started, pii)
            headers = SSE_HEADERS | {CACHE_HEADER: BYPASS.status}
            return StreamingResponse(
                one_event(answer), media_type="text/event-stream", headers=headers
            )
        lookup = await cache_lookup(services, redis, caller, body.question, body.session_id)
        headers = SSE_HEADERS | {CACHE_HEADER: lookup.status}
        if lookup.answer is not None:
            answer = cached_answer(services, caller, body.question, trace_id, lookup, started, pii)
            return StreamingResponse(
                one_event(answer), media_type="text/event-stream", headers=headers
            )
        opts = request_options(services, caller, trace_id, body, redis, pii)
        lock = session_lock(services, redis, caller, body.session_id)
        if lock is not None:
            # Before the 200, so a busy session is a plain 409. If the stream never starts
            # (the client left at once), the lock expires after [api] session_lock_ttl_s.
            with span("session.lock_wait"):
                await lock.acquire()

        async def run(on_event):
            try:
                result = await ask_agent(
                    body.question, config, client, retriever, opts, connect, on_event
                )
                # Charged in the task, so it counts even if the client leaves after the run.
                await charge(quota, result.run.cost_usd, trace_id)
                await cache_store(services, redis, lookup, result, trace_id)
                return result
            finally:
                if lock is not None:
                    await lock.release()

        async def finish(result, error: BaseException | None, tally: Tally) -> tuple[str, dict]:
            if error is not None:
                await charge(quota, tally.cost_usd, trace_id)
                if isinstance(error, McpStartError):
                    api_error = mcp_error(error, config, trace_id)
                elif isinstance(error, RedisError):
                    api_error = state_error(error, config, trace_id)
                else:
                    log.error(
                        "unhandled error in a stream, trace_id=%s",
                        trace_id,
                        exc_info=(type(error), error, error.__traceback__),
                    )
                    save_stopped(services, opts, body.question, trace_id, tally, "internal_error")
                    api_error = ApiError(500, "internal_error", INTERNAL_MESSAGE)
                return "error", error_event(api_error, trace_id, services.metrics)
            run_ = result.run  # its cost was charged in run()
            if (api_error := run_error(run_, config, trace_id)) is not None:
                # S4-15: both models failed; an earlier answer if there is one. The X-Cache
                # header went out with the 200, so only the body says `degraded`.
                degraded = await degraded_answer(
                    services, redis, lookup, result, trace_id, started, pii
                )
                if degraded is not None:
                    return "done", degraded.model_dump()
                return "error", error_event(api_error, trace_id, services.metrics)
            return "done", answer_of(result, trace_id, body.session_id).model_dump()

        async def stopped(tally: Tally) -> None:
            path = save_stopped(services, opts, body.question, trace_id, tally, "cancelled")
            await charge(quota, tally.cost_usd, trace_id)
            log.warning(
                "client disconnected, request cancelled, trace_id=%s, cost so far $%.6f, %s",
                trace_id,
                tally.cost_usd,
                path.name,
            )

        guard = TokenGuard([opts.canary or "", DATA_MARKER_TEXT])  # S4-13
        return StreamingResponse(
            event_stream(run, finish, stopped, guard),
            media_type="text/event-stream",
            headers=headers,
        )

    @app.post("/v1/jobs", status_code=202, response_model=JobAccepted)
    async def submit_job(
        body: JobRequest,
        request: Request,
        response: Response,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        redis: RedisDep,
    ) -> JobAccepted:
        """Queue a batch of questions for the worker (S4-10). It needs no model and no index:
        the worker answers, and `GET /v1/jobs/{job_id}` shows the progress and the results."""
        check_job(body, services)
        # S4-12: the job record in Redis, the worker and every result see only the masks.
        questions = [
            mask_text(q, request.state.trace_id, f"job question {i + 1}").text
            for i, q in enumerate(body.questions)
        ]
        await quota_for(services, redis, caller).admit(n=len(body.questions))
        limits = body.limits.model_dump(exclude_none=True) if body.limits else None
        record = await jobs_for(services, redis).submit(
            caller.name, caller.groups, questions, limits
        )
        url = f"/v1/jobs/{record['job_id']}"
        response.headers["Location"] = url
        log.info(
            "job %s queued by %s: %d questions", record["job_id"], caller.name, record["total"]
        )
        return JobAccepted(
            job_id=record["job_id"], status=record["status"], total=record["total"], status_url=url
        )

    @app.get("/v1/jobs/{job_id}", response_model=JobResponse)
    async def get_job(
        job_id: str,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        redis: RedisDep,
    ) -> JobResponse:
        record = await jobs_for(services, redis).get(caller.name, job_id)
        if record is None:  # another key's job too: whether it exists is not given away
            raise ApiError(404, "job_not_found", "No job with this ID for this API key.")
        return job_response(record)

    @app.get(
        "/v1/traces/{trace_id}",
        responses={
            200: {
                "description": (
                    "The saved trace of a request this API key made: steps, tool results "
                    "without chunk text, guardrails, totals, and (S4-16) spans, timing and "
                    "stages."
                ),
                "content": {"application/json": {"schema": {"type": "object"}}},
            }
        },
    )
    async def get_trace(
        trace_id: Annotated[str, PathParam(pattern=TRACE_ID_PATTERN)],
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
    ) -> JSONResponse:
        """One of this key's traces (S4-16). Another key's trace is 404 like an unknown one,
        so whether it exists is not given away."""
        path = services.path(services.config.api.traces_dir) / f"{trace_id}.json"
        trace = await asyncio.to_thread(read_trace, path)
        if not isinstance(trace, dict) or trace.get("caller") != caller.name:
            message = "No request with this trace ID for this API key."
            raise ApiError(404, "trace_not_found", message)
        return JSONResponse(trace)

    @app.post("/v1/feedback", response_model=FeedbackResponse)
    async def feedback(
        body: FeedbackRequest,
        request: Request,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        redis: RedisDep,
    ) -> FeedbackResponse:
        config = services.config
        memory = memory_for(services, redis, caller)
        correction = body.correction
        if correction is not None:  # S4-12: the feedback log and memory get only the masks
            correction = mask_text(correction, request.state.trace_id, "correction").text
            # S4-13: a correction reaches later prompts through long-term memory
            check_correction(correction, request.state.trace_id)
        try:
            if body.session_id is not None:
                session = await memory.find_session(body.session_id)
                if session is None:
                    raise TargetNotFound(f"session {body.session_id!r} has no turns to rate")
                target = turn_target(session, body.turn)
            else:
                target = own_trace(services, caller, body.trace_id)
            store = await memory.load_store()
            record = await asyncio.to_thread(
                record_feedback,
                store,
                services.path(config.api.feedback_log),
                target,
                body.rating,
                correction,
                config,
                via=f"api:{caller.name}",
            )
        except TargetNotFound as e:
            raise ApiError(404, "not_found", str(e)) from e
        except FeedbackError as e:
            raise ApiError(422, "invalid_feedback", str(e)) from e
        await memory.save_store(store)
        stored = record["stored"]
        return FeedbackResponse(
            rating=body.rating,
            session_id=target.source.get("session"),
            turn=target.source.get("turn"),
            trace_id=body.trace_id,
            stored=FeedbackStored(**stored) if stored else None,
        )

    @app.get("/v1/actions/{action_id}", response_model=ActionResponse)
    async def get_action(
        action_id: str,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        redis: RedisDep,
    ) -> ActionResponse:
        action = await actions_for(services, redis, caller).found(action_id)
        return action_response(action)

    @app.post("/v1/actions/{action_id}/confirm", response_model=ActionResponse)
    async def confirm_action(
        action_id: str,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        redis: RedisDep,
    ) -> ActionResponse:
        action, outcome = await actions_for(services, redis, caller).confirm(action_id)
        log.info("action %s confirmed by %s: %s", action_id, caller.name, outcome)
        return action_response(action, outcome)

    @app.post("/v1/actions/{action_id}/reject", response_model=ActionResponse)
    async def reject_action(
        action_id: str,
        caller: Annotated[Caller, Depends(require_key)],
        services: ServicesDep,
        redis: RedisDep,
    ) -> ActionResponse:
        action, outcome = await actions_for(services, redis, caller).reject(action_id)
        log.info("action %s rejected by %s", action_id, caller.name)
        return action_response(action, outcome)


def mask_text(text: str, trace_id: str, where: str) -> Masked:
    """User text with its personal data masked (S4-12, factory_docs.pii). The log line names
    the kinds and counts only, never a value."""
    with span("pii.mask") as mask_span:
        masked = mask(text)
        # kinds: counts per mask kind, for the S4-17 metrics (never a value)
        mask_span.set(masked=sum(masked.counts.values()), kinds=dict(masked.counts))
    if masked.counts:
        log.info("personal data masked in the %s, trace_id=%s: %s", where, trace_id, masked.counts)
    return masked


def mask_question(body: AskRequest, trace_id: str) -> tuple[AskRequest, dict[str, int]]:
    """The request with its question masked, and the mask counts. Called right after the
    length check, so the quota, the cache key, the session, memory, the ticket request ID, the
    model and every trace see only the masks."""
    masked = mask_text(body.question, trace_id, "question")
    return body.model_copy(update={"question": masked.text}), masked.counts


def input_check(text: str) -> InputVerdict:
    """The S4-13 input check, as a `guardrails.input` span (S4-16)."""
    with span("guardrails.input") as check_span:
        verdict = check_input(text)
        check_span.set(blocked=verdict.blocked)
    return verdict


def check_correction(correction: str, trace_id: str) -> None:
    """A feedback correction that matches the input check is 422 `input_blocked` (S4-13)."""
    verdict = input_check(correction)
    if not verdict.blocked:
        return
    log.warning("feedback correction blocked, trace_id=%s, rules=%s", trace_id, verdict.rules)
    detail = {
        "loc": ["body", "correction"],
        "msg": f"matches the input check: {', '.join(verdict.rules)}",
        "type": "input_blocked",
    }
    message = "The correction looks like an attempt to change the assistant's instructions."
    raise ApiError(422, "input_blocked", message, [detail])


def one_event(answer: AskResponse):
    """A stream of one `done` event: a cache hit, or a blocked request (S4-13)."""

    async def events() -> AsyncIterator[str]:
        yield sse("done", answer.model_dump())

    return events()


def blocked_answer(
    services: Services,
    caller: Caller,
    body: AskRequest,
    trace_id: str,
    verdict: InputVerdict,
    started: float,
    pii: dict[str, int] | None = None,
) -> AskResponse:
    """The reply to a question the input check refused (S4-13), with a small trace of its own
    (`agent_trace_blocked`), so the block is counted with the other requests and feedback on
    its trace ID works. No model call, no session turn, no cache entry."""
    config = services.config
    answer = verdict.refusal()
    elapsed_s = round(time.perf_counter() - started, 3)
    log.warning("input blocked, trace_id=%s, rules=%s", trace_id, verdict.rules)
    trace = {
        "kind": "agent_trace_blocked",
        "trace_id": trace_id,
        "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "caller": caller.name,
        "caller_groups": list(caller.groups),
        "question": body.question,
        **pii_block(pii),
        "session": body.session_id,
        "guardrails": {"input": {"blocked": True, "rules": list(verdict.rules)}},
        "answer": answer,
        "stop_reason": "input_blocked",
        "citations": "none",
        "elapsed_s": elapsed_s,
        "totals": {"model_calls": 0, "tokens": 0, "cost_usd": 0.0},
    }
    save_trace(trace, services.path(config.api.traces_dir), trace_id)
    guardrails = Guardrails(
        citations="none",
        flag=None,
        blocked=True,
        pii_masked=pii or {},
        input_rules=list(verdict.rules),
    )
    return AskResponse(
        trace_id=trace_id,
        answer=answer,
        stop_reason="input_blocked",
        partial=False,
        citations="none",
        guardrails=guardrails,
        model_calls=0,
        tokens=0,
        cost_usd=0.0,
        elapsed_s=elapsed_s,
        session_id=body.session_id,
    )


def pii_block(pii: dict[str, int] | None) -> dict:
    """The trace's record of what was masked in the question (S4-12)."""
    return {"pii": {"masked": dict(pii or {})}}


def check_request(body: AskRequest, services: Services) -> None:
    """The checks a request passes before the agent runs (the schema has already passed):
    the question's length (`[api] max_question_chars`) and the request's limits (never above
    the `[agent]` limits, S4-07). The budgets and the rate limit are in Redis (`quota_for`)."""
    limit = services.config.api.max_question_chars
    if (detail := too_long(body.question, limit, ["body", "question"])) is not None:
        raise ApiError(422, "invalid_request", "The question is too long.", [detail])
    check_limits(body.limits, services)


def check_job(body: JobRequest, services: Services) -> None:
    """A job's checks (S4-10): at most `[jobs] max_questions`, then each question and the
    limits as for one request. All before the job takes a rate slot."""
    config = services.config
    most = config.jobs.max_questions
    if len(body.questions) > most:
        detail = {
            "loc": ["body", "questions"],
            "msg": f"List should have at most {most} items",
            "type": "too_long",
        }
        raise ApiError(422, "invalid_request", f"A job holds at most {most} questions.", [detail])
    limit = config.api.max_question_chars
    details = [
        detail
        for i, question in enumerate(body.questions)
        if (detail := too_long(question, limit, ["body", "questions", i])) is not None
    ]
    if details:
        raise ApiError(422, "invalid_request", "A question is too long; see details.", details)
    check_limits(body.limits, services)


def too_long(question: str, limit: int, loc: list) -> dict | None:
    if len(question) <= limit:
        return None
    return {
        "loc": loc,
        "msg": f"String should have at most {limit} characters",
        "type": "string_too_long",
    }


def check_limits(limits: LimitsIn | None, services: Services) -> None:
    if details := limits_above_config(limits, Limits.from_config(services.config)):
        message = "A request may lower the server's limits, never raise them; see details."
        raise ApiError(422, "invalid_request", message, details)


def limits_above_config(limits: LimitsIn | None, server: Limits) -> list[dict]:
    """A 422 detail for each requested limit above the server's."""
    if limits is None:
        return []
    return [
        {
            "loc": ["body", "limits", name],
            "msg": f"Input should be at most {getattr(server, name)} (the server's limit)",
            "type": "less_than_equal",
        }
        for name, value in limits.model_dump(exclude_none=True).items()
        if value > getattr(server, name)
    ]


def request_limits(config: Config, limits: LimitsIn | None) -> Limits:
    server = Limits.from_config(config)
    return server.with_overrides(**limits.model_dump()) if limits else server


def guard_for(services: Services, redis: Redis) -> Guard:
    """The stage 4 guard (decision 42) over Redis, seeded from `[api] results_dir`."""
    api = services.config.api
    return Guard(redis, api.stop_at_usd, services.path(api.results_dir))


def quota_for(services: Services, redis: Redis, caller: Caller) -> Quota:
    """The key's rate limit and daily budget, and the guard (S4-09)."""
    api = services.config.api
    return Quota(
        redis,
        caller.name,
        api.keys[caller.name],
        guard_for(services, redis),
        services.clock,
    )


async def charge(quota: Quota, cost_usd: float, trace_id: str) -> None:
    with span("quota.charge"):
        await charge_now(quota, cost_usd, trace_id)


async def charge_now(quota: Quota, cost_usd: float, trace_id: str) -> None:
    """Add a request's cost to the key's day and the guard. A Redis failure is logged only:
    the answer is paid for and still goes out (that cost is then missing from Redis; the guard
    counts it again when it is next seeded from the logs)."""
    try:
        await quota.charge(cost_usd)
    except RedisError as e:
        log.warning("cost not counted, Redis failed, trace_id=%s, $%.6f: %r", trace_id, cost_usd, e)


async def under_guard(services: Services, redis: Redis) -> bool:
    try:
        return not await guard_for(services, redis).reached()
    except (RedisError, OSError):
        return False


def jobs_for(services: Services, redis: Redis) -> JobStore:
    return JobStore(redis, services.config.jobs)


def job_response(record: dict) -> JobResponse:
    results = [JobResult(**r) for r in record["results"]]
    cost = sum(r.answer.cost_usd for r in results if r.answer is not None)
    return JobResponse(
        job_id=record["job_id"],
        status=record["status"],
        progress=f"{record['done']}/{record['total']}",
        done=record["done"],
        total=record["total"],
        attempts=record["attempts"],
        cost_usd=round(cost, 8),
        created_at=record["created_at"],
        started_at=record["started_at"],
        finished_at=record["finished_at"],
        error=record["error"],
        results=results,
    )


async def answer_question(
    services: Services,
    caller: Caller,
    body: AskRequest,
    trace_id: str,
    started: float,
    quota: Quota,
    client,
    retriever: Retriever | None,
    redis: Redis,
    connect: ConnectMcp,
    pii: dict[str, int] | None = None,
) -> tuple[AskResponse, str]:
    """One checked and admitted question, as `/v1/ask` answers it and the S4-10 worker answers
    each question of a job: the answer cache, else the agent under the session lock; the real
    cost is charged, and a qualifying answer is cached. Returns the answer and the cache status
    (hit, miss, bypass, or stale for a degraded answer, S4-15). The question is already masked
    (S4-12); pii: the route's mask
    counts, for the trace and the reply (a job question was masked when the job was submitted,
    so the worker passes none). S4-13: a question the input check refuses is answered with a
    refusal and no model call. Raises ApiError (a model or tool failure, a busy session) and
    RedisError."""
    config = services.config
    if (verdict := input_check(body.question)).blocked:  # S4-13: before the cache and model
        return blocked_answer(services, caller, body, trace_id, verdict, started, pii), "bypass"
    lookup = await cache_lookup(services, redis, caller, body.question, body.session_id)
    if lookup.answer is not None:
        answer = cached_answer(services, caller, body.question, trace_id, lookup, started, pii)
        return answer, lookup.status
    opts = request_options(services, caller, trace_id, body, redis, pii)
    lock = session_lock(services, redis, caller, body.session_id)
    if lock is not None:
        with span("session.lock_wait"):
            await lock.acquire()
    try:
        result = await ask_agent(body.question, config, client, retriever, opts, connect)
    except McpStartError as e:
        raise mcp_error(e, config, trace_id) from e
    finally:
        if lock is not None:
            await lock.release()
    run = result.run
    await charge(quota, run.cost_usd, trace_id)
    if (error := run_error(run, config, trace_id)) is not None:
        degraded = await degraded_answer(services, redis, lookup, result, trace_id, started, pii)
        if degraded is not None:  # S4-15: both models failed, an earlier answer instead
            return degraded, STALE
        raise error
    await cache_store(services, redis, lookup, result, trace_id)
    return answer_of(result, trace_id, body.session_id), lookup.status


def memory_for(services: Services, redis: Redis, caller: Caller) -> RedisMemory:
    days = services.config.api.session_ttl_days
    return RedisMemory(redis, Keys(caller.name), days * 86400)


def actions_for(services: Services, redis: Redis, caller: Caller) -> ActionStore:
    api = services.config.api
    outbox = Outbox(services.path(api.outbox))
    return ActionStore(redis, Keys(caller.name), api.action_ttl_hours * 3600, outbox, caller.name)


def session_lock(
    services: Services, redis: Redis, caller: Caller, session_id: str | None
) -> SessionLock | None:
    """The lock of a dialog turn, or None for a request with no session."""
    if session_id is None:
        return None
    api = services.config.api
    key = Keys(caller.name).lock(session_id)
    return SessionLock(redis, key, api.session_lock_ttl_s, api.session_wait_s, api.retry_after_s)


@dataclass(frozen=True)
class CacheLookup:
    """One request's cache lookup (S4-08). status: hit, miss or bypass (a session turn, the
    cache off, or no index build). key and basis: set unless bypassed. answer: a hit's fields."""

    status: str
    key: str | None = None
    basis: dict | None = None
    answer: dict | None = None
    entry: dict | None = None
    stale_key: str | None = None  # S4-15: the looser key, for a degraded answer


BYPASS = CacheLookup("bypass")
STALE = "stale"  # X-Cache of a degraded answer (S4-15)


async def cache_lookup(
    services: Services, redis: Redis, caller: Caller, question: str, session_id: str | None
) -> CacheLookup:
    """Look the request up in the answer cache. The key needs the memory block this key's
    prompt would show, so the key's long-term memory is read here (a Redis error is 503
    `state_unavailable`, as for any Redis failure). A `cache.lookup` span (S4-16)."""
    with span("cache.lookup") as lookup_span:
        lookup = await find_in_cache(services, redis, caller, question, session_id)
        lookup_span.set(status=lookup.status)
    return lookup


async def find_in_cache(
    services: Services, redis: Redis, caller: Caller, question: str, session_id: str | None
) -> CacheLookup:
    config = services.config
    ttl = config.api.cache_ttl_s
    if session_id is not None or ttl == 0 or services.index_build is None:
        return BYPASS
    basis = await asyncio.to_thread(cache_basis, config, services.index_build)
    store = await memory_for(services, redis, caller).load_store()
    block = memory_block(store.entries, None, config.memory.max_corrections_shown)
    key = cache_key(basis, question, caller.groups, block)
    stale = stale_key(question, caller.groups, block)
    entry = await AnswerCache(redis, ttl).get(key)
    answer = hit_fields(entry) if entry is not None else None
    if answer is None:
        return CacheLookup("miss", key, basis, stale_key=stale)
    return CacheLookup("hit", key, basis, answer, entry, stale)


def hit_fields(entry: dict) -> dict | None:
    """The answer fields of a cache entry, None when the entry is not one (read as a miss)."""
    try:
        return {
            "answer": str(entry["answer"]),
            "stop_reason": entry["stop_reason"],
            "partial": bool(entry["partial"]),
            "citations": entry["citations"],
            "guardrails": Guardrails(**entry["guardrails"]),
        }
    except (KeyError, TypeError, ValueError):
        return None


async def cache_store(
    services: Services, redis: Redis, lookup: CacheLookup, result: RequestResult, trace_id: str
) -> None:
    """Store a missed answer when it qualifies (cache.not_cacheable). A Redis failure here is
    logged only: the answer is paid for and still goes to the client."""
    if lookup.status != "miss" or lookup.key is None:
        return
    with span("cache.store") as store_span:
        stored = await store_in_cache(services, redis, lookup, result, trace_id)
        store_span.set(stored=stored)


async def store_in_cache(
    services: Services, redis: Redis, lookup: CacheLookup, result: RequestResult, trace_id: str
) -> bool:
    """Whether the answer was stored."""
    config = services.config
    reason = not_cacheable(result.run, config, getattr(result.tickets, "pending", []))
    if reason is not None:
        log.info("answer not cached, trace_id=%s: %s", trace_id, reason)
        return False
    entry = cache_entry(result.run, trace_id, lookup.basis or {})
    cache = AnswerCache(redis, config.api.cache_ttl_s)
    try:
        await cache.put_both(lookup.key, lookup.stale_key, config.fallback.stale_ttl_s, entry)
    except RedisError as e:
        log.warning("answer not cached, Redis failed, trace_id=%s: %r", trace_id, e)
        return False
    return True


DEGRADED_NOTICE = (
    "The model service is unavailable, so this is an earlier answer to the same question, "
    "stored at {stored_at}. It may not reflect changes made since then."
)
OLDER_SETUP_NOTE = " It was made with an earlier setup (model, prompt, tools or index)."


async def degraded_answer(
    services: Services,
    redis: Redis,
    lookup: CacheLookup,
    result: RequestResult,
    trace_id: str,
    started: float,
    pii: dict[str, int] | None = None,
) -> AskResponse | None:
    """The honest degradation of S4-15 (decision 40): when the run ended with a transient model
    failure (both models down, or the primary down with no fallback) and the question has a
    stale entry (service.cache), that earlier answer with `degraded: true` and a notice that
    says when it was stored. None otherwise, so the caller answers 503. A session turn has no
    stale key, so it never gets one. The request's saved trace gets a `degraded` block. A Redis
    failure here is logged, and the caller answers 503."""
    run = result.run
    if lookup.stale_key is None or not transient_failure(run.trace):
        return None
    try:
        with span("cache.stale"):
            entry = await AnswerCache(redis, 0).get(lookup.stale_key)
    except RedisError as e:
        log.warning("stale lookup failed, Redis failed, trace_id=%s: %r", trace_id, e)
        return None
    fields = hit_fields(entry) if entry is not None else None
    if fields is None:
        return None
    stored_at = entry.get("stored_at") or "an earlier time"
    older = entry.get("basis") != lookup.basis
    notice = DEGRADED_NOTICE.format(stored_at=stored_at) + (OLDER_SETUP_NOTE if older else "")
    fields["guardrails"] = fields["guardrails"].model_copy(update={"pii_masked": pii or {}})
    block = {
        "source_trace_id": entry.get("source_trace_id"),
        "stored_at": entry.get("stored_at"),
        "stale_key": lookup.stale_key,
        "older_setup": older,
        "answer": fields["answer"],
    }
    try:
        annotate_trace(result.trace_path, {"degraded": block})
    except (OSError, json.JSONDecodeError) as e:
        log.warning("degraded answer not written to the trace, trace_id=%s: %r", trace_id, e)
    log.warning(
        "degraded answer: both models failed, stale entry from %s, trace_id=%s",
        stored_at,
        trace_id,
    )
    return AskResponse(
        trace_id=trace_id,
        model_calls=run.model_calls,
        tokens=run.tokens,
        cost_usd=round(run.cost_usd, 8),
        elapsed_s=round(time.perf_counter() - started, 3),
        fallback=fallback_used(run.trace),
        degraded=True,
        notice=notice,
        **fields,
    )


def annotate_trace(path: Path, extra: dict) -> None:
    """Add keys to a saved trace in place (S4-15: a degraded answer belongs to the trace of the
    request that failed, so one request still has one trace)."""
    trace = json.loads(path.read_text(encoding="utf-8"))
    trace.update(extra)
    path.write_text(json.dumps(trace, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def cached_answer(
    services: Services,
    caller: Caller,
    question: str,
    trace_id: str,
    lookup: CacheLookup,
    started: float,
    pii: dict[str, int] | None = None,
) -> AskResponse:
    """The reply of a cache hit, with a small trace of its own (`agent_trace_cached`), so
    feedback on this trace ID works and the hit is counted with the other requests. The PII
    counts are this request's, not the cached answer's (S4-12)."""
    config = services.config
    answer = dict(lookup.answer or {})
    if "guardrails" in answer:
        answer["guardrails"] = answer["guardrails"].model_copy(update={"pii_masked": pii or {}})
    entry = lookup.entry or {}
    elapsed_s = round(time.perf_counter() - started, 3)
    trace = {
        "kind": "agent_trace_cached",
        "trace_id": trace_id,
        "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "caller": caller.name,
        "caller_groups": list(caller.groups),
        "question": question,
        **pii_block(pii),
        "answer": answer["answer"],
        "stop_reason": answer["stop_reason"],
        "citations": answer["citations"],
        "cache": {
            "status": "hit",
            "key": lookup.key,
            "source_trace_id": entry.get("source_trace_id"),
            "stored_at": entry.get("stored_at"),
        },
        "elapsed_s": elapsed_s,
        "totals": {"model_calls": 0, "tokens": 0, "cost_usd": 0.0},
    }
    save_trace(trace, services.path(config.api.traces_dir), trace_id)
    return AskResponse(
        trace_id=trace_id,
        model_calls=0,
        tokens=0,
        cost_usd=0.0,
        elapsed_s=elapsed_s,
        **answer,
    )


def request_options(
    services: Services,
    caller: Caller,
    trace_id: str,
    body: AskRequest,
    redis: Redis,
    pii: dict[str, int] | None = None,
) -> RequestOptions:
    """One API request as `ask_agent` runs it: the key's groups, its limits, memory and session
    in Redis, a deferred ticket handler (decision 39), the trace named after the trace ID, with
    the PII mask counts and without chunk text (S4-12, decision 43), and the S4-13 guardrails:
    a fresh canary, the document warning line and the output checks. S4-15: the fallback model
    and the breaker (a setup with no fallback client still records the model errors)."""
    config = services.config
    store = actions_for(services, redis, caller)
    tickets = DeferredTickets(
        store.outbox,
        service_request_id(caller.name, body.question),
        body.question,
        store,
        trace_id,
    )
    return RequestOptions(
        limits=request_limits(config, body.limits),
        confirm=tickets.confirm,
        groups=caller.groups,
        session=body.session_id,
        outbox=store.outbox.path,
        traces_dir=services.path(config.api.traces_dir),
        trace_name=trace_id,
        memory=memory_for(services, redis, caller),
        tickets=tickets,
        caller=caller.name,
        trace_extra=pii_block(pii),
        trace_filter=without_chunk_text,
        canary=(canary := new_canary()),
        warn_documents=True,
        check_output=output_hook(canary),
        fallback=replace(services.fallback or FallbackSetup(client=None), label=trace_id),
    )


def read_trace(path: Path) -> object:
    """A saved trace, None when there is none or it is not JSON."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def own_trace(services: Services, caller: Caller, trace_id: str):
    """The feedback target of a request this API key made (another key's trace is 404, so
    whether it exists is not given away)."""
    path = services.path(services.config.api.traces_dir) / f"{trace_id}.json"
    trace = read_trace(path)
    if not isinstance(trace, dict) or trace.get("caller") != caller.name:
        raise TargetNotFound(f"no request {trace_id} for this API key")
    return trace_target(path)


def action_response(action: dict, outcome: str | None = None) -> ActionResponse:
    fields = {k: action.get(k) for k in ActionResponse.model_fields if k in action}
    return ActionResponse(**fields, status=status_of(action), outcome=outcome)


async def redis_up(redis: Redis | None) -> bool:
    if redis is None:
        return False
    try:
        return bool(await asyncio.wait_for(redis.ping(), PING_TIMEOUT_S))
    except (RedisError, OSError, TimeoutError):
        return False


def get_override(request: Request, dependency: Callable, default):
    """A dependency's test override, called by hand (/readyz must not fail when it is down)."""
    override = request.app.dependency_overrides.get(dependency)
    return override() if override is not None else default


def state_error(error: RedisError, config: Config, trace_id: str) -> ApiError:
    log.error("Redis failed, trace_id=%s: %r", trace_id, error)
    return ApiError(503, "state_unavailable", STATE_MESSAGE, None, config.api.retry_after_s)


def mcp_error(error: McpStartError, config: Config, trace_id: str) -> ApiError:
    log.error("MCP server did not start, trace_id=%s: %s", trace_id, error)
    message = "A tool service did not start; try again later."
    return ApiError(503, "tool_unavailable", message, None, config.api.retry_after_s)


def run_error(run: AgentRun, config: Config, trace_id: str) -> ApiError | None:
    """The error a finished run is reported as, or None: a model failure (the fallback's too,
    S4-15) is 503 with Retry-After, unless the caller finds a degraded answer first."""
    if run.stop_reason != "model_error":
        return None
    log.warning("model error, trace_id=%s: %s", trace_id, run.trace.get("error"))
    message = "The model service is unavailable; try again later."
    return ApiError(503, "model_unavailable", message, None, config.api.retry_after_s)


def answer_of(result: RequestResult, trace_id: str, session_id: str | None) -> AskResponse:
    run = result.run
    session = (run.trace.get("memory") or {}).get("session") or {}
    pending = getattr(result.tickets, "pending", [])
    warnings = pending_warnings(run.trace)  # S4-13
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
        session_id=session_id,
        turn=session.get("turn") if session_id else None,
        fallback=fallback_used(run.trace),
        pending_actions=[
            PendingAction(
                **{k: a[k] for k in PendingAction.model_fields if k != "warnings"},
                warnings=warnings,
            )
            for a in pending
        ],
    )


def error_event(error: ApiError, trace_id: str, metrics: Metrics | None = None) -> dict:
    """The data of a stream's `error` event: the same envelope as an HTTP error, counted with
    the HTTP errors (S4-17: the stream's status was already 200)."""
    if metrics is not None:
        metrics.api_error(error.code)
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
        "caller": opts.caller,
        "question": question,
        **(opts.trace_extra or {}),
        "model": config.agent.model,
        "caller_groups": list(opts.groups or ()),
        "stop_reason": stop_reason,
        "steps": tally.steps,
        "totals": tally.totals(),
        "note": "Built from the stream's events; a model call cut off mid-stream has no usage.",
    }
    return save_trace(trace, opts.traces_dir, trace_id)

"""Prometheus metrics for the four signals, S4-17 (decision 36: `prometheus_client`, Prometheus in
compose). Not the stage 1 `factory_docs.metrics`, which scores extraction runs.

Where the numbers come from:
- **The finished trace of each request** (factory_docs.tracing, `request_trace(on_finish=...)`):
  `observe_trace` reads the spans (every stage's time, model attempts, tool calls, guardrails,
  masked personal data) and the saved trace (the outcome, the cache status, the fallback, the
  cost). So a metric and the trace file of the same request never disagree, and no stage has a
  second timer. The API counts its requests; the worker, a separate process, its job questions.
- **The HTTP middleware** (service.app.TraceIdMiddleware): every request's route template,
  method, status and API key name, its duration (a stream until its last byte), and the requests
  in flight.
- **The error envelope** (service.errors): every error code the service answers with, the
  stream's `error` events included (rate_limited, daily_budget_exhausted, model_unavailable...).
- **The model client** (`AsyncOpenRouterClient(on_attempt_error=...)`): every failed HTTP
  attempt with its status, the retried ones too, so a provider 429 that a retry hid is counted.
- **Redis, at scrape time** (`refresh_state`, the API only): the numbers the API and the worker
  share. The job queue, the jobs being answered, the live workers, the stage 4 guard, and each
  key's spend today and requests in this minute's window, next to their limits.

"Not in documents" (user's choice, 2026-12-13; `docs/METRICS.md`): the stage 3 agent answers in
free text, with no refusal flag, so an answer counts as `not_in_documents` when the run ended
`answered`, called at least one document tool, and cited nothing. It is a proxy: an uncited
answer that does state a value counts too. `fd_searches_total{weak_match}` sits next to it.

Labels come only from bounded sets: route templates, API key names from config, model keys,
span names, error codes, tool names, outcomes. Never a trace ID, a question or a path value.

**Series start at 0** (`init_series`). A labelled series exists only once it is first used, and
Prometheus' `rate()` and `increase()` cannot see the event that created it: the first 503 or
the first "not in documents" answer would be lost to an alert, and a share over no series is
empty, not 0 (seen in the first live run, 2026-12-13). So at start each process creates the
series an alert or a share reads (outcomes per endpoint and key, error codes, model call
outcomes, fallbacks, guardrail events, masked data kinds, the answer routes' main statuses).
"""

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from redis.asyncio import Redis

from factory_docs.config import ROOT, Config
from factory_docs.pii import RULES as PII_RULES
from factory_docs.service.jobs import QUEUE, WORKERS, alive_key, processing_key
from factory_docs.service.quota import WINDOW_S, Guard, as_usd, day_of
from factory_docs.service.state import Keys

log = logging.getLogger("factory_docs.service.metrics")

# Seconds: from a Redis call (a few ms) to an agent request that waits out both models' retries
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120)
DOCUMENT_TOOLS = frozenset({"search_corpus", "read_chunk", "lookup_product", "find_by_cas"})
NO_KEY = "-"  # a request with no valid API key
NO_RESPONSE = "no_response"  # a timeout or a network error: no HTTP status
OTHER = "other"
OUTCOMES = (
    "cited",
    "not_in_documents",
    "no_tool",
    "partial",
    "input_blocked",
    "output_blocked",
    "degraded",
    "model_error",
    "cached",
    "cancelled",
    "error",
)
# The codes the service answers with (service.errors and the ApiError raises), for init_series
API_ERROR_CODES = (
    "action_confirmed",
    "action_not_found",
    "action_rejected",
    "budget_exhausted",
    "daily_budget_exhausted",
    "index_not_ready",
    "input_blocked",
    "internal_error",
    "invalid_feedback",
    "invalid_request",
    "job_not_found",
    "method_not_allowed",
    "model_unavailable",
    "not_found",
    "not_ready",
    "rate_limited",
    "session_busy",
    "state_unavailable",
    "tool_unavailable",
    "trace_not_found",
    "unauthorized",
)
# Model call outcomes an alert reads: ok, the statuses models.ModelCallError can end with, and
# no_response (a timeout or a network error)
MODEL_OUTCOMES = ("ok", "402", "408", "429", "500", "502", "503", "504", NO_RESPONSE)
FALLBACK_REASONS = ("primary_failed", "breaker_open")
GUARDRAIL_KINDS = ("input_blocked", "output_blocked", "document_flagged")
JOB_OUTCOMES = ("done", "failed", "released", "reaped_requeued", "reaped_failed", "reaped_dropped")
ANSWER_ROUTES = {  # route template -> the statuses its requests are counted with from the start
    ("/v1/ask", "POST"): ("200", "429", "500", "503"),
    ("/v1/ask/stream", "POST"): ("200", "429", "500", "503"),
    ("/v1/jobs", "POST"): ("202", "429"),
}


def outcome_of(trace: Mapping) -> str | None:
    """What the request's answer was, from its saved trace; None when the trace is not an
    answer (another route, or a request that saved nothing). Rules in the module docstring."""
    kind = trace.get("kind")
    if kind == "agent_trace_blocked":
        return "input_blocked"
    if kind == "agent_trace_cached":
        return "cached"
    if kind == "agent_trace_stopped":
        return "cancelled" if trace.get("stop_reason") == "cancelled" else "error"
    if kind != "agent_trace":
        return None
    if trace.get("degraded"):
        return "degraded"
    if ((trace.get("guardrails") or {}).get("output") or {}).get("blocked"):
        return "output_blocked"
    stop_reason = trace.get("stop_reason")
    if stop_reason == "model_error":
        return "model_error"
    if stop_reason != "answered":
        return "partial"
    if not document_tools_called(trace):
        return "no_tool"
    return "not_in_documents" if citation_status(trace) == "none" else "cited"


def document_tools_called(trace: Mapping) -> bool:
    return any(
        result.get("name") in DOCUMENT_TOOLS
        for step in trace.get("steps") or []
        for result in step.get("tool_results") or []
    )


def citation_status(trace: Mapping) -> str | None:
    """The citation check's status: a dict in an agent trace, a plain string in the small
    traces of the service."""
    citations = trace.get("citations")
    if isinstance(citations, Mapping):
        return citations.get("status")
    return citations


def cache_status(trace: Mapping, spans: list[dict]) -> str:
    if trace.get("kind") == "agent_trace_cached":
        return "hit"
    if trace.get("degraded"):
        return "stale"
    for s in spans:
        if s["name"] == "cache.lookup" and s["attrs"].get("status"):
            return str(s["attrs"]["status"])
    return "bypass"


@dataclass(eq=False)  # a registry keys its collectors by identity
class StateCollector(Collector):
    """The Redis numbers of the last scrape, as gauges (`refresh_state` fills `snapshot`). A
    scrape whose Redis read failed shows only `fd_redis_up 0`, not stale values."""

    snapshot: dict = field(default_factory=dict)
    redis_up: bool = False
    breaker_open: bool | None = None

    def collect(self) -> Iterable[GaugeMetricFamily]:
        yield GaugeMetricFamily(
            "fd_redis_up",
            "1 when the last scrape read the shared state from Redis.",
            value=1 if self.redis_up else 0,
        )
        if self.breaker_open is not None:
            yield GaugeMetricFamily(
                "fd_model_breaker_open",
                "1 while this process skips the primary model after a failure (per process).",
                value=1 if self.breaker_open else 0,
            )
        s = self.snapshot
        if not (self.redis_up and s):
            return
        for name, doc, key in (
            ("fd_jobs_queued", "Jobs waiting in the queue.", "queued"),
            ("fd_jobs_processing", "Jobs a worker is answering now.", "processing"),
            ("fd_workers_alive", "Workers with a live heartbeat.", "workers_alive"),
            ("fd_guard_spent_usd", "The stage 4 guard's total spend in USD.", "guard_spent"),
            (
                "fd_guard_limit_usd",
                "The stage 4 guard's limit in USD ([api] stop_at_usd).",
                "guard_limit",
            ),
        ):
            yield GaugeMetricFamily(name, doc, value=s[key])
        for name, doc, key in (
            ("fd_key_spent_today_usd", "An API key's spend this UTC day in USD.", "spent"),
            ("fd_key_daily_limit_usd", "An API key's daily budget in USD.", "daily_limit"),
            (
                "fd_key_rate_window_requests",
                "An API key's requests in this minute's window.",
                "window",
            ),
            (
                "fd_key_rate_limit_per_minute",
                "An API key's requests per minute limit.",
                "rate_limit",
            ),
        ):
            family = GaugeMetricFamily(name, doc, labels=["key"])
            for caller, values in sorted(s["keys"].items()):
                family.add_metric([caller], values[key])
            yield family


class Metrics:
    """Every metric of one process, on its own registry (the API and the worker each have one,
    and every test app a fresh one). models: model slug -> config key, so the spans' model
    names (the provider's slug) and the client's (the config key) share one label."""

    def __init__(self, registry: CollectorRegistry | None = None, models: Mapping | None = None):
        self.registry = registry or CollectorRegistry()
        self.models = dict(models or {})
        r = self.registry
        # Latency
        self.http_duration = Histogram(
            "fd_http_request_duration_seconds",
            "HTTP request time, a stream until its last byte.",
            ["route", "method"],
            buckets=BUCKETS,
            registry=r,
        )
        self.answer_duration = Histogram(
            "fd_answer_duration_seconds",
            "End-to-end time of an answered question (trace timing.e2e_s), jobs included.",
            ["endpoint", "cache"],
            buckets=BUCKETS,
            registry=r,
        )
        self.ttft = Histogram(
            "fd_model_ttft_seconds",
            "Time to the first token of a streamed model call.",
            ["model"],
            buckets=BUCKETS,
            registry=r,
        )
        self.stage_duration = Histogram(
            "fd_stage_duration_seconds",
            "Time of each stage of a request (one trace span: search.rerank, model.call...).",
            ["stage"],
            buckets=BUCKETS,
            registry=r,
        )
        # Traffic
        self.http_requests = Counter(
            "fd_http_requests",
            "HTTP requests by route, method, status and API key name.",
            ["route", "method", "status", "key"],
            registry=r,
        )
        self.answers = Counter(
            "fd_answers",
            "Answered questions by endpoint, API key name and outcome (module docstring).",
            ["endpoint", "key", "outcome"],
            registry=r,
        )
        self.tokens = Counter(
            "fd_model_tokens",
            "Model tokens.",
            ["model", "kind"],
            registry=r,
        )
        self.cost = Counter(
            "fd_cost_usd",
            "Model cost in USD by API key name and model.",
            ["key", "model"],
            registry=r,
        )
        self.tool_calls = Counter(
            "fd_tool_calls",
            "Tool calls by tool and status.",
            ["tool", "status"],
            registry=r,
        )
        # Errors
        self.api_errors = Counter(
            "fd_api_errors",
            "Error replies and stream error events by code.",
            ["code"],
            registry=r,
        )
        self.model_calls = Counter(
            "fd_model_calls",
            "Model calls by model, role (primary or fallback) and outcome (ok, an HTTP "
            "status, no_response or cancelled), after the client's retries.",
            ["model", "role", "outcome"],
            registry=r,
        )
        self.provider_errors = Counter(
            "fd_provider_attempt_errors",
            "Failed HTTP attempts to the model provider, the retried ones too.",
            ["model", "status"],
            registry=r,
        )
        self.fallbacks = Counter(
            "fd_fallbacks",
            "Requests that switched to the fallback model, by reason.",
            ["reason"],
            registry=r,
        )
        self.guardrails = Counter(
            "fd_guardrail_events",
            "Guardrail events: input_blocked, output_blocked, document_flagged.",
            ["kind"],
            registry=r,
        )
        self.pii = Counter(
            "fd_pii_masked",
            "Masked personal data values by kind.",
            ["kind"],
            registry=r,
        )
        self.searches = Counter(
            "fd_searches",
            "Corpus searches by whether the best hit was a weak match.",
            ["weak_match"],
            registry=r,
        )
        # Saturation
        self.in_flight = Gauge(
            "fd_http_requests_in_flight",
            "HTTP requests being served by this process.",
            ["route"],
            registry=r,
        )
        self.jobs = Counter(
            "fd_jobs",
            "Jobs a worker finished or gave back, by outcome.",
            ["outcome"],
            registry=r,
        )
        self.state = StateCollector()
        r.register(self.state)

    def init_series(self, config: Config, endpoints: Iterable[str]) -> None:
        """Create at 0 every series an alert or a share reads (module docstring). endpoints:
        `ask` and `ask_stream` for the API, `job` for the worker."""
        endpoints = tuple(endpoints)
        keys = sorted(config.api.keys)
        roles = [(config.agent.model, "primary")]
        if config.fallback.model:
            roles.append((config.fallback.model, "fallback"))
        for endpoint in endpoints:
            for key in keys:
                for outcome in OUTCOMES:
                    self.answers.labels(endpoint, key, outcome)
        for code in API_ERROR_CODES:
            self.api_errors.labels(code)
        for model, role in roles:
            for outcome in MODEL_OUTCOMES:
                self.model_calls.labels(model, role, outcome)
                if outcome != "ok":
                    self.provider_errors.labels(model, outcome)
            for kind in ("prompt", "completion"):
                self.tokens.labels(model, kind)
            for key in keys:
                self.cost.labels(key, model)
        for reason in FALLBACK_REASONS:
            self.fallbacks.labels(reason)
        for kind in GUARDRAIL_KINDS:
            self.guardrails.labels(kind)
        for kind in sorted({rule.kind.lower() for rule in PII_RULES}):
            self.pii.labels(kind)
        for weak in ("true", "false"):
            self.searches.labels(weak)
        if "job" in endpoints:
            for outcome in JOB_OUTCOMES:
                self.jobs.labels(outcome)
        else:
            for (route, method), statuses in ANSWER_ROUTES.items():
                for status in statuses:
                    for key in keys:
                        self.http_requests.labels(route, method, status, key)

    def model_key(self, model: object) -> str:
        """A config model key for a slug or key the spans name (`other` for an unknown one, so
        a new provider slug cannot add labels without bound)."""
        if not isinstance(model, str) or not model:
            return OTHER
        if model in self.models.values():
            return model
        if model in self.models:
            return self.models[model]
        for slug, key in self.models.items():
            if model.startswith(slug):  # a dated variant of the slug
                return key
        return OTHER

    # --- the hooks ---------------------------------------------------------------------------

    def attempt_error(self, model_key: str):
        """The `on_attempt_error` hook of one model client."""

        def hook(status: int | None) -> None:
            self.provider_errors.labels(model_key, str(status) if status else NO_RESPONSE).inc()

        return hook

    def api_error(self, code: str) -> None:
        self.api_errors.labels(code).inc()

    def http_request(self, route: str, method: str, status: int, key: str, seconds: float):
        self.http_requests.labels(route, method, str(status), key).inc()
        self.http_duration.labels(route, method).observe(seconds)

    def observe_trace(self, trace: Mapping, endpoint: str | None) -> None:
        """Count one finished request from its trace (module docstring)."""
        spans = [s for s in trace.get("spans") or [] if isinstance(s, Mapping)]
        key = str(trace.get("caller") or NO_KEY)
        self._spans(spans, key)
        self._trace(trace, spans, endpoint, key)

    def _spans(self, spans: list[Mapping], key: str) -> None:
        for s in spans:
            name, attrs = s["name"], s.get("attrs") or {}
            if s.get("duration_s") is not None:
                self.stage_duration.labels(name).observe(s["duration_s"])
            if name == "model.call" and s.get("status") == "ok":
                model = self.model_key(attrs.get("model"))
                if attrs.get("ttft_s") is not None:
                    self.ttft.labels(model).observe(attrs["ttft_s"])
                for kind in ("prompt", "completion"):
                    if attrs.get(f"{kind}_tokens"):
                        self.tokens.labels(model, kind).inc(attrs[f"{kind}_tokens"])
                if attrs.get("cost_usd"):
                    self.cost.labels(key, model).inc(attrs["cost_usd"])
            elif name == "model.attempt":
                self.model_calls.labels(
                    self.model_key(attrs.get("model")),
                    str(attrs.get("role") or OTHER),
                    attempt_outcome(s),
                ).inc()
            elif name == "tool" and attrs.get("status"):
                self.tool_calls.labels(str(attrs.get("name")), str(attrs["status"])).inc()
            elif name == "guardrails.input" and attrs.get("blocked"):
                self.guardrails.labels("input_blocked").inc()
            elif name == "guardrails.documents" and attrs.get("flagged"):
                self.guardrails.labels("document_flagged").inc(attrs["flagged"])
            elif name == "pii.mask":
                for kind, n in (attrs.get("kinds") or {}).items():
                    self.pii.labels(str(kind)).inc(n)

    def _trace(self, trace: Mapping, spans: list, endpoint: str | None, key: str) -> None:
        outcome = outcome_of(trace)
        if outcome is None:
            return
        cache = cache_status(trace, spans)
        self.answers.labels(endpoint or OTHER, key, outcome).inc()
        e2e = (trace.get("timing") or {}).get("e2e_s")
        if e2e is not None:
            self.answer_duration.labels(endpoint or OTHER, cache).observe(e2e)
        if outcome == "output_blocked":
            self.guardrails.labels("output_blocked").inc()
        fallback = trace.get("fallback") or {}
        if fallback.get("used"):
            self.fallbacks.labels(str(fallback.get("reason") or OTHER)).inc()
        for search in trace.get("searches") or []:
            if search.get("status") == "ok":
                self.searches.labels("true" if search.get("weak_match") else "false").inc()

    def job_finished(self, outcome: str) -> None:
        self.jobs.labels(outcome).inc()

    # --- scrape time -------------------------------------------------------------------------

    async def refresh_state(
        self, redis: Redis | None, config: Config, now: float, breaker_open: bool | None = None
    ) -> None:
        """Read the shared numbers from Redis for this scrape (the API only: the worker's
        registry would count them twice). A failure or a timeout leaves `fd_redis_up 0`."""
        self.state.breaker_open = breaker_open
        if redis is None:
            self.state.redis_up, self.state.snapshot = False, {}
            return
        try:
            snapshot = await asyncio.wait_for(
                read_state(redis, config, now), config.metrics.redis_timeout_s
            )
        except Exception as e:  # Redis down, a timeout: the scrape still answers
            log.warning("metrics: shared state not read from Redis: %r", e)
            self.state.redis_up, self.state.snapshot = False, {}
            return
        self.state.redis_up, self.state.snapshot = True, snapshot


def attempt_outcome(span: Mapping) -> str:
    status = span.get("status")
    if status == "ok":
        return "ok"
    if status == "cancelled":
        return "cancelled"
    error_status = (span.get("attrs") or {}).get("error_status")
    return str(error_status) if error_status else NO_RESPONSE


async def read_state(redis: Redis, config: Config, now: float) -> dict:
    """The gauges `StateCollector` shows, read from Redis."""
    api = config.api
    guard = Guard(redis, api.stop_at_usd, ROOT / api.results_dir)
    guard_spent = await guard.total()  # seeds the total from the logs when Redis has none
    workers = sorted(await redis.smembers(WORKERS))
    names = sorted(api.keys)
    window, day = int(now // WINDOW_S), day_of(now)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.llen(QUEUE)
        for worker in workers:
            pipe.llen(processing_key(worker))
            pipe.exists(alive_key(worker))
        for name in names:
            pipe.get(Keys(name).spent(day))
            pipe.get(Keys(name).rate(window))
        values = await pipe.execute()
    queued, rest = values[0], values[1:]
    per_worker, per_key = rest[: 2 * len(workers)], rest[2 * len(workers) :]
    keys = {}
    for i, name in enumerate(names):
        spent, count = per_key[2 * i], per_key[2 * i + 1]
        limits = api.keys[name]
        keys[name] = {
            "spent": as_usd(spent),
            "daily_limit": limits.daily_usd,
            "window": int(count or 0),
            "rate_limit": limits.requests_per_minute,
        }
    return {
        "queued": int(queued),
        "processing": sum(int(n) for n in per_worker[0::2]),
        "workers_alive": sum(int(n) for n in per_worker[1::2]),
        "guard_spent": guard_spent,
        "guard_limit": api.stop_at_usd,
        "keys": keys,
    }


def model_slugs(config: Config) -> dict[str, str]:
    """slug -> key of every model in config, for `Metrics(models=...)`."""
    return {m.slug: key for key, m in config.models.items() if getattr(m, "slug", None)}

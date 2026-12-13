"""Prometheus metrics for the four signals through the API (S4-17, decision 36; service.metrics).

One scripted run sends the requests the task names through the real routes: answers with and
without a citation, a greeting, a cache hit, an attack, a stream, personal data, a 401, a 422, a
fallback answer, both models down, a queued job and a rate limit. It uses a real in-memory
hybrid search, a scripted model, a fake MCP server and fakeredis, so there is no network. Then
one `GET /metrics` is parsed, and each test checks one signal. The outcome rules, the label
rules, the worker's registry and the model client's attempt hook have tests of their own.
"""

import asyncio
import json
import re
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import generate_latest
from prometheus_client.parser import text_string_to_metric_families
from redis.exceptions import ConnectionError as RedisConnectionError

from factory_docs.config import ROOT
from factory_docs.model_faults import FaultTransport, parse_model_faults
from factory_docs.models import ModelCallError
from factory_docs.openrouter import AsyncOpenRouterClient
from factory_docs.service.app import get_model_client, get_redis, get_retriever
from factory_docs.service.metrics import (
    BUCKETS,
    OUTCOMES,
    Metrics,
    model_slugs,
    outcome_of,
)
from factory_docs.tracing import request_trace, span
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.test_openrouter import MESSAGES, MODEL, REPLY, SETTINGS, TOOLS
from tests.test_service import (
    CONFIG,
    DEMO,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
)
from tests.test_service_fallback import QUESTION as FLASH_QUESTION
from tests.test_service_fallback import answered_then_both_down, with_fallback
from tests.test_service_jobs import jobs_app, run, submit, worker_for
from tests.test_service_quota import Clock, keys_with
from tests.test_service_stream import STREAM, events_of, terminal
from tests.test_service_tracing import (
    ANSWER,
    ATTACK,
    BUILD,
    QUESTION,
    SEARCH,
    retriever,  # noqa: F401 - the in-memory hybrid search fixture
)

PRIMARY = CONFIG.agent.model  # the config key: haiku-5.5
PRIMARY_SLUG = CONFIG.models[PRIMARY].slug
FALLBACK = CONFIG.fallback.model
RPM = 13  # the key's limit in the scripted run
SLOTS = 10  # the rate slots the script takes before it fills the window: 8 asks, 1 stream, 1 job
FILL = RPM - SLOTS + 1  # then 3 more answers and one 429
NOT_STATED = "The documents do not state the boiling point of Solvent A."
PHONE_QUESTION = "Call me on +380 67 123 45 67 about the flash point of Solvent A."


def from_primary(turn):
    """A scripted turn as the primary answers it: the provider's slug in the reply."""
    return replace(turn, response=replace(turn.response, response_model=PRIMARY_SLUG))


def answer_turn(text: str, cost_usd: float = 0.0002, ttft_s: float | None = None):
    turn = from_primary(text_turn(text, cost_usd=cost_usd))
    return replace(turn, response=replace(turn.response, ttft_s=ttft_s))


def searching(text: str = ANSWER, ttft_s: float | None = None) -> ScriptedClient:
    return ScriptedClient(
        [from_primary(tool_turn(SEARCH, cost_usd=0.0001)), answer_turn(text, ttft_s=ttft_s)]
    )


def down(status: int) -> ModelCallError:
    return ModelCallError(f"HTTP {status} (gave up after 4 attempts)", status, 4, transient=True)


def set_primary(app, client) -> None:
    app.dependency_overrides[get_model_client] = lambda: client


def metrics_app(tmp_path, search_index, rpm: int = RPM):
    app = build(tmp_path, searching(), keys=keys_with(rpm, 0.5))
    app.dependency_overrides[get_retriever] = lambda: search_index
    app.state.services.index_build = BUILD  # the answer cache is on
    return app


def scrape(http) -> dict[str, list]:
    """GET /metrics, parsed: sample name -> [(labels, value)]."""
    response = http.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    return parsed(response.text)


def parsed(text: str) -> dict[str, list]:
    samples: dict[str, list] = {}
    for family in text_string_to_metric_families(text):
        for s in family.samples:
            samples.setdefault(s.name, []).append((s.labels, s.value))
    return samples


def value(samples: dict, name: str, **labels) -> float:
    """The sum of a sample's values over every series whose labels include `labels`."""
    return sum(
        v
        for series_labels, v in samples.get(name, [])
        if all(series_labels.get(k) == str(want) for k, want in labels.items())
    )


@pytest.fixture
def scripted(tmp_path, retriever):  # noqa: F811 - the fixture imported above
    """The scripted run (module docstring): returns the app, the parsed scrape, the scrape's
    text and the replies."""
    app = metrics_app(tmp_path, retriever)
    # a fixed clock: on the real one the script can cross a minute boundary, which resets the
    # rate window, and the last fill request is 200 instead of 429 (CI run 49125550212)
    app.state.services.clock = Clock()
    http = TestClient(app)
    replies = {}

    def ask(name, question, client=None, **kw):
        if client is not None:
            set_primary(app, client)
        replies[name] = http.post("/v1/ask", json={"question": question}, headers=DEMO, **kw)
        return replies[name]

    assert ask("cited", QUESTION, searching()).json()["citations"] == "ok"
    assert ask("hit", QUESTION).headers["X-Cache"] == "hit"
    ask("not_in_documents", "What is the boiling point of Solvent A?", searching(NOT_STATED))
    ask("greeting", "Hello!", ScriptedClient([answer_turn("Hello! Ask me about an SDS.")]))
    assert ask("attack", ATTACK).json()["stop_reason"] == "input_blocked"
    assert ask("pii", PHONE_QUESTION, searching()).json()["guardrails"]["pii_masked"] == {
        "phone": 1
    }
    set_primary(app, searching(ttft_s=0.05))
    stream = http.post(STREAM, json={"question": "Solvent A flash point?"}, headers=DEMO)
    assert terminal(events_of(stream.text))[0] == "done"

    # the primary is down: the fallback answers, then both are down
    with_fallback(app, ScriptedClient([], forever=text_turn("From the fallback.")))
    assert ask("fallback", "Hi there", ScriptedClient([], forever=down(503))).json()["fallback"]
    with_fallback(app, ScriptedClient([], forever=down(429)))
    assert ask("both_down", "Hi again").status_code == 503

    # errors before the agent
    replies["no_key"] = http.post("/v1/ask", json={"question": "Hi"})
    replies["empty"] = http.post("/v1/ask", json={"question": " "}, headers=DEMO)
    assert replies["no_key"].status_code == 401 and replies["empty"].status_code == 422

    # a job waits in the queue (no worker runs here), then the key is over its limit
    assert submit(http, ["Hi"]).status_code == 202
    set_primary(app, ScriptedClient([], forever=answer_turn("Hi.")))
    statuses = [ask(f"fill{i}", f"Question {i}").status_code for i in range(FILL)]
    assert statuses == [200] * (FILL - 1) + [429]
    replies["stream"] = stream

    text = http.get("/metrics").text
    return app, scrape(http), text, replies


# the four signals


def test_latency_end_to_end_ttft_and_every_stage(scripted):
    app, m, _, _ = scripted
    assert value(m, "fd_http_request_duration_seconds_count", route="/v1/ask", method="POST") >= 9
    assert value(m, "fd_http_request_duration_seconds_count", route="/v1/ask/stream") == 1
    assert value(m, "fd_answer_duration_seconds_count", endpoint="ask", cache="miss") >= 4
    assert value(m, "fd_answer_duration_seconds_count", endpoint="ask", cache="hit") == 1
    assert value(m, "fd_answer_duration_seconds_count", endpoint="ask_stream") == 1
    assert value(m, "fd_model_ttft_seconds_count", model=PRIMARY) == 1  # the streamed answer
    assert value(m, "fd_model_ttft_seconds_sum", model=PRIMARY) == pytest.approx(0.05)
    for stage in (
        "guardrails.input",
        "cache.lookup",
        "search.embed",
        "search.vector",
        "search.bm25",
        "search.rerank",
        "model.call",
        "tool",
        "mcp.start",
        "guardrails.output",
        "quota.admit",
    ):
        assert value(m, "fd_stage_duration_seconds_count", stage=stage) >= 1, stage
    buckets = {
        float(labels["le"])
        for labels, _ in m["fd_stage_duration_seconds_bucket"]
        if labels["le"] != "+Inf"
    }
    assert buckets == {float(b) for b in BUCKETS}


def test_traffic_by_endpoint_key_outcome_and_model(scripted):
    _, m, _, replies = scripted
    assert value(m, "fd_http_requests_total", route="/v1/ask", status=200, key="demo") >= 6
    assert value(m, "fd_http_requests_total", route="/v1/jobs", method="POST", status=202) == 1
    assert value(m, "fd_http_requests_total", route="/v1/ask", status=401, key="-") == 1
    for outcome, n in (
        ("cited", 2),  # the first question and the one with a phone number
        ("cached", 1),
        ("not_in_documents", 1),
        ("input_blocked", 1),
        ("model_error", 1),
    ):
        assert value(m, "fd_answers_total", endpoint="ask", key="demo", outcome=outcome) == n
    assert value(m, "fd_answers_total", endpoint="ask_stream", outcome="cited") == 1
    assert value(m, "fd_answers_total", endpoint="ask", outcome="no_tool") >= 2  # greeting, fills
    assert value(m, "fd_model_tokens_total", model=PRIMARY, kind="prompt") > 0
    assert value(m, "fd_model_tokens_total", model=PRIMARY, kind="completion") > 0
    paid = sum(
        r.json()["cost_usd"] for r in replies.values() if r.status_code == 200 and r.text[0] == "{"
    )
    paid += terminal(events_of(replies["stream"].text))[1]["cost_usd"]
    assert paid > 0
    assert value(m, "fd_cost_usd_total", key="demo") == pytest.approx(paid, rel=1e-6)
    assert value(m, "fd_tool_calls_total", tool="search_corpus", status="ok") == 4


def test_errors_provider_fallback_guardrails_and_not_in_documents(scripted):
    _, m, _, _ = scripted
    assert value(m, "fd_http_requests_total", route="/v1/ask", status=503) == 1
    assert value(m, "fd_api_errors_total", code="model_unavailable") == 1
    assert value(m, "fd_api_errors_total", code="unauthorized") == 1
    assert value(m, "fd_api_errors_total", code="invalid_request") == 1
    assert value(m, "fd_api_errors_total", code="rate_limited") == 1
    assert value(m, "fd_model_calls_total", model=PRIMARY, role="primary", outcome="503") == 2
    assert value(m, "fd_model_calls_total", model=FALLBACK, role="fallback", outcome="ok") == 1
    assert value(m, "fd_model_calls_total", model=FALLBACK, role="fallback", outcome="429") == 1
    assert value(m, "fd_model_calls_total", model=PRIMARY, role="primary", outcome="ok") >= 10
    assert value(m, "fd_fallbacks_total", reason="primary_failed") == 2
    assert value(m, "fd_guardrail_events_total", kind="input_blocked") == 1
    assert value(m, "fd_pii_masked_total", kind="phone") == 1
    assert (
        value(m, "fd_searches_total", weak_match="false")
        + value(m, "fd_searches_total", weak_match="true")
        == 4
    )
    # the share of "not in documents" answers, as the README's PromQL computes it
    answers = value(m, "fd_answers_total")
    assert value(m, "fd_answers_total", outcome="not_in_documents") / answers > 0


def test_saturation_in_flight_queue_budgets_and_rate_windows(scripted):
    app, m, _, _ = scripted
    assert value(m, "fd_redis_up") == 1
    assert value(m, "fd_http_requests_in_flight", route="/metrics") == 1  # the scrape itself
    assert value(m, "fd_http_requests_in_flight", route="/v1/ask") == 0
    assert value(m, "fd_jobs_queued") == 1
    assert value(m, "fd_jobs_processing") == 0 and value(m, "fd_workers_alive") == 0
    assert value(m, "fd_key_rate_window_requests", key="demo") == RPM + 1  # the 429 counts too
    assert value(m, "fd_key_rate_limit_per_minute", key="demo") == RPM
    assert value(m, "fd_key_daily_limit_usd", key="demo") == 0.5
    spent = value(m, "fd_key_spent_today_usd", key="demo")
    assert spent == pytest.approx(value(m, "fd_cost_usd_total", key="demo"), rel=1e-6)
    assert value(m, "fd_guard_spent_usd") == pytest.approx(spent, rel=1e-6)
    assert value(m, "fd_guard_limit_usd") == CONFIG.api.stop_at_usd
    assert value(m, "fd_model_breaker_open") == 0  # cooldown 0 in with_fallback
    assert value(m, "fd_key_spent_today_usd", key="ehs-demo") == 0


def test_the_scrape_holds_no_question_mask_trace_id_or_secret(scripted):
    _, _, text, replies = scripted
    for secret in (QUESTION, PHONE_QUESTION, "+380", "[PHONE_1]", ATTACK, "d" * 32, NOT_STATED):
        assert secret not in text
    for reply in replies.values():
        assert reply.headers["X-Trace-Id"] not in text


def test_a_degraded_answer_is_counted_with_the_stale_cache(tmp_path):
    app, http, _ = answered_then_both_down(tmp_path)
    response = http.post("/v1/ask", json={"question": FLASH_QUESTION}, headers=DEMO)
    assert response.json()["degraded"] is True
    m = scrape(http)
    assert value(m, "fd_answers_total", outcome="degraded") == 1
    assert value(m, "fd_answer_duration_seconds_count", endpoint="ask", cache="stale") == 1
    assert value(m, "fd_model_calls_total", role="primary", outcome="503") == 1
    assert value(m, "fd_model_calls_total", role="fallback", outcome="429") == 1
    assert value(m, "fd_stage_duration_seconds_count", stage="cache.stale") == 1


# the worker


def test_the_worker_counts_its_job_questions_and_how_its_jobs_end(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    assert submit(http, ["Hi", "Hello"]).status_code == 202
    worker = worker_for(app, ScriptedClient([], forever=answer_turn("An answer.", 0.001)))
    worker.metrics = Metrics(models=model_slugs(CONFIG))  # its own, as the worker process has
    run(worker.step(timeout_s=0.1))
    m = parsed(generate_latest(worker.metrics.registry).decode())
    assert value(m, "fd_answers_total", endpoint="job", key="demo", outcome="no_tool") == 2
    assert value(m, "fd_answer_duration_seconds_count", endpoint="job") == 2
    assert value(m, "fd_cost_usd_total", key="demo", model=PRIMARY) == pytest.approx(0.002)
    assert value(m, "fd_jobs_total", outcome="done") == 1
    assert "fd_jobs_queued" not in m  # the shared Redis numbers are the API's to show
    # the API's own registry did not count the worker's questions
    assert value(scrape(http), "fd_answers_total", endpoint="job") == 0


# rules


def agent_trace(**fields) -> dict:
    base = {
        "kind": "agent_trace",
        "stop_reason": "answered",
        "citations": {"status": "ok"},
        "steps": [{"tool_results": [{"name": "search_corpus"}]}],
        "guardrails": {"output": {"blocked": False}},
    }
    return base | fields


@pytest.mark.parametrize(
    ("trace", "outcome"),
    [
        (agent_trace(), "cited"),
        (agent_trace(citations={"status": "repaired"}), "cited"),
        (agent_trace(citations={"status": "failed"}), "cited"),  # flagged, but it cites
        (agent_trace(citations={"status": "none"}), "not_in_documents"),
        (
            agent_trace(
                citations={"status": "none"},
                steps=[{"tool_results": [{"name": "lookup_product", "status": "access_denied"}]}],
            ),
            "not_in_documents",  # the rule counts any document tool call (user's choice)
        ),
        (agent_trace(citations={"status": "none"}, steps=[{}]), "no_tool"),
        (
            agent_trace(
                citations={"status": "none"},
                steps=[{"tool_results": [{"name": "create_review_ticket"}]}],
            ),
            "no_tool",  # not a document tool
        ),
        (agent_trace(stop_reason="max_steps"), "partial"),
        (agent_trace(stop_reason="model_error"), "model_error"),
        (agent_trace(stop_reason="model_error", degraded={"stored_at": "x"}), "degraded"),
        (agent_trace(guardrails={"output": {"blocked": True}}), "output_blocked"),
        ({"kind": "agent_trace_blocked", "citations": "none"}, "input_blocked"),
        ({"kind": "agent_trace_cached", "citations": "ok"}, "cached"),
        ({"kind": "agent_trace_stopped", "stop_reason": "cancelled"}, "cancelled"),
        ({"kind": "agent_trace_stopped", "stop_reason": "internal_error"}, "error"),
        ({"trace_id": "x", "spans": []}, None),  # a route that saved no trace
    ],
)
def test_the_outcome_of_a_trace(trace, outcome):
    assert outcome_of(trace) == outcome
    assert outcome is None or outcome in OUTCOMES


def test_the_series_alerts_and_shares_read_start_at_zero(tmp_path):
    """Before any request (init_series): Prometheus' rate() and increase() cannot see the event
    that creates a series, and a share over no series is empty instead of 0."""
    m = scrape(TestClient(build(tmp_path)))
    for endpoint in ("ask", "ask_stream"):
        for key in CONFIG.api.keys:
            for outcome in OUTCOMES:
                series = [
                    v
                    for labels, v in m["fd_answers_total"]
                    if labels == {"endpoint": endpoint, "key": key, "outcome": outcome}
                ]
                assert series == [0.0], (endpoint, key, outcome)
    for code in ("rate_limited", "model_unavailable", "internal_error", "input_blocked"):
        assert ({"code": code}, 0.0) in m["fd_api_errors_total"]
    for model, role in ((PRIMARY, "primary"), (FALLBACK, "fallback")):
        for outcome in ("ok", "429", "503", "no_response"):
            labels = {"model": model, "role": role, "outcome": outcome}
            assert (labels, 0.0) in m["fd_model_calls_total"]
        assert ({"model": model, "status": "503"}, 0.0) in m["fd_provider_attempt_errors_total"]
    assert ({"reason": "primary_failed"}, 0.0) in m["fd_fallbacks_total"]
    assert {labels["kind"] for labels, _ in m["fd_pii_masked_total"]} == {
        "email",
        "phone",
        "tax_id",
        "iban",
        "card",
    }
    assert value(m, "fd_http_requests_total", route="/v1/ask", status=503, key="demo") == 0
    assert ({"route": "/v1/ask", "method": "POST", "status": "503", "key": "demo"}, 0.0) in m[
        "fd_http_requests_total"
    ]
    assert "fd_jobs_total" not in m  # the worker's, not the API's


def test_the_workers_series_start_at_zero_too():
    metrics = Metrics(models=model_slugs(CONFIG))
    metrics.init_series(CONFIG, ["job"])
    m = parsed(generate_latest(metrics.registry).decode())
    assert ({"endpoint": "job", "key": "demo", "outcome": "not_in_documents"}, 0.0) in m[
        "fd_answers_total"
    ]
    assert ({"outcome": "reaped_failed"}, 0.0) in m["fd_jobs_total"]
    assert "fd_http_requests_total" not in m


def test_routes_are_counted_by_their_template_never_by_a_path_value(tmp_path):
    http = TestClient(build(tmp_path))
    job_id = "0" * 32
    assert http.get(f"/v1/jobs/{job_id}", headers=DEMO).status_code == 404
    assert http.get("/no/such/path").status_code == 404
    assert http.put("/v1/ask", headers=DEMO).status_code == 405
    m = scrape(http)
    assert value(m, "fd_http_requests_total", route="/v1/jobs/{job_id}", status=404) == 1
    assert value(m, "fd_http_requests_total", route="unmatched", status=404) == 1
    assert value(m, "fd_http_requests_total", route="/v1/ask", method="PUT", status=405) == 1
    routes = {labels["route"] for labels, _ in m["fd_http_requests_total"]}
    assert job_id not in json.dumps(sorted(routes))


def test_metrics_needs_no_key_and_is_not_rate_limited_or_documented(tmp_path):
    app = build(tmp_path, keys=keys_with(1, 0.5))
    http = TestClient(app)
    for _ in range(3):
        assert http.get("/metrics").status_code == 200
    assert "/metrics" not in http.get("/openapi.json").json()["paths"]


def test_with_redis_down_the_scrape_still_answers(tmp_path):
    class DownRedis:
        def __getattr__(self, name):
            async def fail(*args, **kwargs):
                raise RedisConnectionError("down")

            return fail

        def pipeline(self, *args, **kwargs):
            raise RedisConnectionError("down")

    app = build(tmp_path)
    app.dependency_overrides[get_redis] = lambda: DownRedis()
    m = scrape(TestClient(app))
    assert value(m, "fd_redis_up") == 0
    assert "fd_jobs_queued" not in m and "fd_guard_spent_usd" not in m  # no stale values


def test_an_observer_that_fails_does_not_break_the_request(caplog):
    def broken(trace):
        raise RuntimeError("observer bug")

    with request_trace("t" * 32, on_finish=broken):
        with span("stage"):
            pass
    assert "trace observer failed" in caplog.text


def test_without_a_tracer_nothing_is_observed():
    seen = []
    with span("stage"):  # the CLI and the evals: no tracer, so no observer either
        pass
    with request_trace("t" * 32, on_finish=seen.append):
        pass
    assert len(seen) == 1 and seen[0]["spans"] == [] and seen[0]["trace_id"] == "t" * 32


def test_model_names_map_to_config_keys_and_unknown_ones_to_other():
    metrics = Metrics(models=model_slugs(CONFIG))
    assert metrics.model_key(PRIMARY_SLUG) == PRIMARY
    assert metrics.model_key(PRIMARY) == PRIMARY
    assert metrics.model_key(f"{PRIMARY_SLUG}-20261201") == PRIMARY
    assert metrics.model_key("someone/new-model") == "other"
    assert metrics.model_key(None) == "other"


# the model client's attempt hook (a provider 429 or 503 that a retry hid)


@pytest.mark.anyio
@pytest.mark.parametrize(("faults", "seen"), [("503:1", [503]), ("429:2", [429, 429])])
async def test_a_retried_provider_error_is_reported_and_counted(faults, seen):
    statuses: list = []

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=REPLY)

    async def sleep(seconds: float) -> None:
        pass

    metrics = Metrics()
    hook = metrics.attempt_error(PRIMARY)

    def both(status):
        statuses.append(status)
        hook(status)

    transport = FaultTransport(parse_model_faults(faults), httpx.MockTransport(handler))
    client = AsyncOpenRouterClient(
        SETTINGS, MODEL, "test-key", transport=transport, sleep=sleep, on_attempt_error=both
    )
    async with client:
        turn = await client.chat_with_tools(MESSAGES, TOOLS)
    assert turn.response.attempts == len(seen) + 1  # the call itself succeeded
    assert statuses == seen
    expected = metrics.registry.get_sample_value(
        "fd_provider_attempt_errors_total", {"model": PRIMARY, "status": str(seen[0])}
    )
    assert expected == len(seen)


@pytest.mark.anyio
async def test_a_timeout_is_counted_as_no_response():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=REPLY)

    async def sleep(seconds: float) -> None:
        pass

    metrics = Metrics()
    transport = FaultTransport(parse_model_faults("timeout:1"), httpx.MockTransport(handler))
    client = AsyncOpenRouterClient(
        SETTINGS,
        MODEL,
        "test-key",
        transport=transport,
        sleep=sleep,
        on_attempt_error=metrics.attempt_error(PRIMARY),
    )
    async with client:
        await client.chat_with_tools(MESSAGES, TOOLS)
    sample = metrics.registry.get_sample_value(
        "fd_provider_attempt_errors_total", {"model": PRIMARY, "status": "no_response"}
    )
    assert sample == 1


def test_without_a_hook_the_client_reports_nothing():
    async def go():
        async def handler(request):
            return httpx.Response(200, json=REPLY)

        async def sleep(seconds):
            pass

        transport = FaultTransport(parse_model_faults("503:1"), httpx.MockTransport(handler))
        client = AsyncOpenRouterClient(SETTINGS, MODEL, "k", transport=transport, sleep=sleep)
        async with client:
            return await client.chat_with_tools(MESSAGES, TOOLS)

    assert asyncio.run(go()).response.attempts == 2


# the README


def test_the_readme_table_names_exactly_the_registered_metrics():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("\n### Metrics\n", 1)[1].split("Things to know", 1)[0]
    documented = set(re.findall(r"`(fd_[a-z_]+)`", section))
    metrics = Metrics()
    metrics.state.redis_up, metrics.state.breaker_open = True, False
    metrics.state.snapshot = {
        "queued": 0,
        "processing": 0,
        "workers_alive": 0,
        "guard_spent": 0.0,
        "guard_limit": 5.0,
        "keys": {"demo": {"spent": 0.0, "daily_limit": 0.5, "window": 0, "rate_limit": 20}},
    }
    registered = set()
    for family in metrics.registry.collect():
        registered.add(f"{family.name}_total" if family.type == "counter" else family.name)
    assert documented == registered

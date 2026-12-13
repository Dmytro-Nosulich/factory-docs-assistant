"""Model fallback and honest degradation through the API (S4-15, decision 40).

- a primary that fails with 503, 429 or a timeout: the fallback model answers (200,
  `fallback: true`), and that answer is not cached;
- both models down: a request without a session gets the stale entry of the same question (200,
  `degraded: true`, `X-Cache: stale`, a notice); otherwise 503 `model_unavailable` with
  Retry-After;
- no combination of model failures gives a 500 (a matrix of real clients over fault transports).

No network: scripted clients, or the real async client over `FaultTransport` over
`httpx.MockTransport`; fakeredis; a fake MCP server.
"""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from factory_docs.agent import Prices
from factory_docs.fallback import Breaker, FallbackSetup
from factory_docs.model_faults import FaultTransport, parse_model_faults
from factory_docs.models import ModelCallError
from factory_docs.openrouter import AsyncOpenRouterClient
from factory_docs.service.app import get_model_client
from factory_docs.service.cache import KEY_PREFIX, STALE_PREFIX
from tests.agent_helpers import ScriptedClient, text_turn
from tests.test_openrouter import MODEL, REPLY, SETTINGS
from tests.test_openrouter_async import text_stream
from tests.test_service import (
    DEMO,
    EHS,
    assert_envelope,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
    trace_of,
)
from tests.test_service_cache import ask, cached_app, set_config
from tests.test_service_jobs import job_id_of, jobs_app, submit, worker_for
from tests.test_service_stream import stream, terminal

PRIMARY_ANSWER = "The flash point is -17 °C (primary)."
FALLBACK_ANSWER = "The flash point is -17 °C (fallback)."
QUESTION = "What is the flash point of Borvida acetone?"


def down(status: int | None = 503) -> ModelCallError:
    return ModelCallError(f"HTTP {status} (gave up after 4 attempts)", status, 4, transient=True)


def primary_ok() -> ScriptedClient:
    return ScriptedClient([], forever=text_turn(PRIMARY_ANSWER, cost_usd=0.001))


def primary_down(status: int | None = 503) -> ScriptedClient:
    return ScriptedClient([], forever=down(status))


def fallback_ok() -> ScriptedClient:
    return ScriptedClient([], forever=text_turn(FALLBACK_ANSWER, cost_usd=0.002))


def with_fallback(app, fallback, cooldown_s: float = 0.0) -> None:
    """Give a test app a fallback client, as the lifespan would (cooldown 0: no breaker skip)."""
    app.state.services.fallback = FallbackSetup(
        client=fallback,
        model_key="gpt-6-luna",
        slug="openai/gpt-6-luna",
        prices=Prices(0.10, 0.50),
        breaker=Breaker(cooldown_s),
    )


def set_primary(app, client) -> None:
    app.dependency_overrides[get_model_client] = lambda: client


def keys(app, prefix: str) -> list[str]:
    return asyncio.run(app.state.redis.keys(f"{prefix}*"))


def answered_then_both_down(tmp_path, **api):
    """An app whose primary answered QUESTION once (cached under both keys), then lost both
    models, with the exact entry gone (its 24 h TTL ran out) and the stale one kept."""
    app = cached_app(tmp_path, primary_ok(), **api)
    with_fallback(app, ScriptedClient([], forever=down(429)))
    http = TestClient(app)
    first = ask(http, QUESTION)
    assert first.status_code == 200 and first.headers["X-Cache"] == "miss"
    assert len(keys(app, STALE_PREFIX)) == 1
    asyncio.run(app.state.redis.delete(*keys(app, KEY_PREFIX)))
    set_primary(app, primary_down())
    return app, http, first.json()


# the fallback answers


@pytest.mark.parametrize("status", [503, 429, None])
def test_a_primary_failure_is_answered_by_the_fallback_and_not_cached(tmp_path, status):
    app = cached_app(tmp_path, primary_down(status))
    fallback = fallback_ok()
    with_fallback(app, fallback)
    response = ask(TestClient(app), QUESTION)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["answer"] == FALLBACK_ANSWER and body["fallback"] is True
    assert body["degraded"] is False and body["notice"] is None
    assert body["cost_usd"] == pytest.approx(0.002) and len(fallback.seen) == 1
    trace = trace_of(tmp_path, body["trace_id"])
    block = trace["fallback"]
    assert block["used"] is True and block["reason"] == "primary_failed"
    assert block["model_key"] == "gpt-6-luna" and block["errors"][0]["status"] == status
    assert keys(app, KEY_PREFIX) == [] and keys(app, STALE_PREFIX) == []


def test_a_healthy_primary_answers_alone_and_its_answer_is_stored_under_both_keys(tmp_path):
    app = cached_app(tmp_path, primary_ok())
    fallback = fallback_ok()
    with_fallback(app, fallback)
    body = ask(TestClient(app), QUESTION).json()
    assert body["answer"] == PRIMARY_ANSWER and body["fallback"] is False
    assert fallback.seen == []
    assert trace_of(tmp_path, body["trace_id"])["fallback"]["used"] is False
    assert len(keys(app, KEY_PREFIX)) == 1 and len(keys(app, STALE_PREFIX)) == 1
    (stale,) = keys(app, STALE_PREFIX)
    ttl = asyncio.run(app.state.redis.ttl(stale))
    assert app.state.services.config.fallback.stale_ttl_s - 10 <= ttl


def test_the_breaker_sends_the_next_request_straight_to_the_fallback(tmp_path):
    app = cached_app(tmp_path, primary_down())
    with_fallback(app, fallback_ok(), cooldown_s=30)
    http = TestClient(app)
    ask(http, "first question")
    primary = primary_ok()
    set_primary(app, primary)
    body = ask(http, "second question").json()
    assert body["fallback"] is True and primary.seen == []
    assert trace_of(tmp_path, body["trace_id"])["fallback"]["reason"] == "breaker_open"


def test_the_stream_is_answered_by_the_fallback(tmp_path):
    app = cached_app(tmp_path, primary_down())
    with_fallback(app, fallback_ok())
    response, events = stream(app, QUESTION)
    kind, data = terminal(events)
    assert kind == "done" and data["fallback"] is True and data["answer"] == FALLBACK_ANSWER
    tokens = "".join(d["text"] for k, d in events if k == "token")
    assert tokens == FALLBACK_ANSWER


def test_a_job_question_is_answered_by_the_fallback(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id = job_id_of(submit(http, [QUESTION]))
    worker = worker_for(app, primary_down())
    with_fallback(app, fallback_ok())
    worker.services.fallback = app.state.services.fallback
    asyncio.run(worker.step(timeout_s=0.1))
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "done"
    answer = job["results"][0]["answer"]
    assert answer["fallback"] is True and answer["answer"] == FALLBACK_ANSWER


# both models down


def test_both_down_gives_the_stale_answer_marked_degraded(tmp_path):
    app, http, first = answered_then_both_down(tmp_path)
    response = ask(http, QUESTION)
    assert response.status_code == 200, response.text
    assert response.headers["X-Cache"] == "stale"
    body = response.json()
    assert body["degraded"] is True and body["answer"] == PRIMARY_ANSWER
    assert body["fallback"] is True  # the fallback was tried
    assert "model service is unavailable" in body["notice"]
    assert "earlier setup" not in body["notice"]
    assert body["trace_id"] == response.headers["X-Trace-Id"] != first["trace_id"]
    trace = trace_of(tmp_path, body["trace_id"])
    assert trace["stop_reason"] == "model_error"
    assert trace["degraded"]["source_trace_id"] == first["trace_id"]
    assert trace["degraded"]["older_setup"] is False


def test_a_stale_answer_from_an_earlier_setup_says_so(tmp_path):
    app, http, _ = answered_then_both_down(tmp_path)
    set_config(
        app, agent=app.state.services.config.agent.model_copy(update={"prompt_version": "v5"})
    )
    body = ask(http, QUESTION).json()
    assert body["degraded"] is True and "earlier setup" in body["notice"]


def test_both_down_with_no_stale_entry_is_503_with_retry_after(tmp_path):
    app = cached_app(tmp_path, primary_down())
    with_fallback(app, ScriptedClient([], forever=down(None)))
    response = ask(TestClient(app), QUESTION)
    assert_envelope(response, 503, "model_unavailable")
    assert response.headers["Retry-After"] == str(app.state.services.config.api.retry_after_s)


def test_another_groups_key_gets_no_stale_answer(tmp_path):
    app, http, _ = answered_then_both_down(tmp_path)
    assert_envelope(ask(http, QUESTION, headers=EHS), 503, "model_unavailable")


def test_a_session_turn_never_gets_a_stale_answer(tmp_path):
    app, http, _ = answered_then_both_down(tmp_path)
    response = ask(http, QUESTION, session_id="s1")
    assert_envelope(response, 503, "model_unavailable")


def test_a_failure_that_is_not_transient_gets_no_stale_answer(tmp_path):
    app, http, _ = answered_then_both_down(tmp_path)
    set_primary(app, ScriptedClient([], forever=ModelCallError("HTTP 400", 400, 1)))
    assert_envelope(ask(http, QUESTION), 503, "model_unavailable")


def test_with_no_fallback_configured_a_primary_failure_still_gets_the_stale_answer(tmp_path):
    app, http, _ = answered_then_both_down(tmp_path)
    app.state.services.fallback = None
    body = ask(http, QUESTION).json()
    assert body["degraded"] is True and body["fallback"] is False


def test_the_stream_gives_the_degraded_answer_as_done_or_an_error_event(tmp_path):
    app, _, _ = answered_then_both_down(tmp_path)
    _, events = stream(app, QUESTION)
    kind, data = terminal(events)
    assert kind == "done" and data["degraded"] is True and data["answer"] == PRIMARY_ANSWER

    _, events = stream(app, "a question never answered before")
    kind, data = terminal(events)
    assert kind == "error" and data["error"]["code"] == "model_unavailable"
    assert data["retry_after_s"] == app.state.services.config.api.retry_after_s


def test_a_job_question_gets_the_degraded_answer_or_the_503_error(tmp_path):
    app = jobs_app(tmp_path, cache=True)
    set_primary(app, primary_ok())
    http = TestClient(app)
    assert ask(http, QUESTION).status_code == 200
    asyncio.run(app.state.redis.delete(*keys(app, KEY_PREFIX)))
    job_id = job_id_of(submit(http, [QUESTION, "a question never answered before"]))
    worker = worker_for(app, primary_down())
    worker.services.fallback = FallbackSetup(
        client=ScriptedClient([], forever=down(503)),
        model_key="gpt-6-luna",
        slug="openai/gpt-6-luna",
        prices=Prices(0.10, 0.50),
        breaker=Breaker(0),
    )
    asyncio.run(worker.step(timeout_s=0.1))
    results = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()["results"]
    assert results[0]["answer"]["degraded"] is True
    assert results[1]["status"] == "error"
    assert results[1]["error"]["code"] == "model_unavailable"


# never a 500: real clients over fault transports


def text_reply(text: str):
    message = {"role": "assistant", "content": text}
    return {**REPLY, "choices": [{"finish_reason": "stop", "message": message}]}


def http_client(name: str, outcome: str) -> AsyncOpenRouterClient:
    """The real async client. outcome: ok, a fault kind (503, 429, timeout, tls) through
    FaultTransport, or 400 / 402 straight from the mock server (no retry, not transient)."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if outcome in ("400", "402"):
            return httpx.Response(int(outcome), json={"error": {"message": "refused"}})
        body = json.loads(request.content)
        text = f"An answer from {name}."
        if body.get("stream"):
            return text_stream(text)
        return httpx.Response(200, json=text_reply(text))

    async def no_wait(_):
        return None

    faults = parse_model_faults(outcome if outcome in ("503", "429", "timeout", "tls") else "")
    transport = FaultTransport(faults, httpx.MockTransport(handler))
    return AsyncOpenRouterClient(SETTINGS, MODEL, "test-key", transport=transport, sleep=no_wait)


@pytest.mark.parametrize("route", ["ask", "stream"])
@pytest.mark.parametrize("fallback", ["ok", "503", "429", "timeout", "tls", "400"])
@pytest.mark.parametrize("primary", ["ok", "503", "429", "timeout", "tls", "400", "402"])
def test_no_combination_of_model_failures_is_a_500(tmp_path, route, primary, fallback):
    app = cached_app(tmp_path, http_client("primary", primary))
    with_fallback(app, http_client("fallback", fallback))
    if route == "ask":
        response = TestClient(app, raise_server_exceptions=False).post(
            "/v1/ask", json={"question": QUESTION}, headers=DEMO
        )
        status = response.status_code
        body = response.json()
        outcome = body.get("answer") if status == 200 else body["error"]["code"]
    else:
        response, events = stream(app, QUESTION)
        status = response.status_code
        kind, data = terminal(events)
        outcome = data["answer"] if kind == "done" else data["error"]["code"]
    assert status != 500 and status in (200, 503)
    if primary == "ok":
        expected = "An answer from primary."
    elif primary in ("400", "402"):  # the fallback is not tried
        expected = "model_unavailable"
    elif fallback == "ok":
        expected = "An answer from fallback."
    else:
        expected = "model_unavailable"
    assert outcome == expected

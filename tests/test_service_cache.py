"""The answer cache (S4-08): a repeated stateless question is answered from Redis with no model
call, the key changes with everything the answer depends on, and nothing is stored that a fresh
run could answer differently or that had an effect a hit would skip.

No network: a scripted model, fakeredis and a fake MCP server (tests/test_service.py). `build`
does not run the lifespan, so these tests set the index build ID by hand (with none, the cache
is bypassed, which keeps every other service test uncached).
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from factory_docs.agent import AgentRun
from factory_docs.memory import NO_MEMORY, Entry
from factory_docs.models import ModelCallError, ToolCall
from factory_docs.service.cache import (
    KEY_PREFIX,
    cache_basis,
    cache_key,
    normalize_question,
    not_cacheable,
)
from factory_docs.service.state import Keys, entry_json
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.test_service import (
    CONFIG,
    DEMO,
    EHS,
    assert_envelope,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
    trace_of,
)
from tests.test_service_stream import events_of, terminal

ANSWER = "Hello, I answer from the SDS corpus."
BUILD = "test-build"
STREAM = "/v1/ask/stream"


def cached_app(tmp_path, client, redis=None, **api):
    app = build(tmp_path, client, redis=redis, **api)
    app.state.services.index_build = BUILD
    return app


def answering(text: str = ANSWER) -> ScriptedClient:
    """A model that gives the same answer to every request."""
    return ScriptedClient([], forever=text_turn(text, cost_usd=0.001))


def ask(http, question: str = "Hi", headers=DEMO, **extra):
    return http.post("/v1/ask", json={"question": question, **extra}, headers=headers)


def cache_keys(app) -> list[str]:
    return asyncio.run(app.state.redis.keys(f"{KEY_PREFIX}*"))


def set_config(app, **sections):
    """Replace config sections of a running app (as an operator's change and restart would)."""
    services = app.state.services
    services.config = services.config.model_copy(update=sections)


# hit and miss


def test_a_repeated_question_is_a_hit_with_no_model_call_and_its_own_trace(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    first, second = ask(http), ask(http)

    assert first.headers["X-Cache"] == "miss" and second.headers["X-Cache"] == "hit"
    assert len(client.seen) == 1
    a, b = first.json(), second.json()
    assert b["answer"] == a["answer"] == ANSWER
    assert (b["citations"], b["guardrails"]) == (a["citations"], a["guardrails"])
    assert (b["model_calls"], b["tokens"], b["cost_usd"]) == (0, 0, 0.0)
    assert a["cost_usd"] == 0.001 and b["trace_id"] != a["trace_id"]
    trace = trace_of(tmp_path, b["trace_id"])
    assert trace["kind"] == "agent_trace_cached" and trace["caller"] == "demo"
    assert trace["cache"]["source_trace_id"] == a["trace_id"]
    assert trace["totals"]["cost_usd"] == 0.0
    assert len(cache_keys(app)) == 1


def test_case_and_spacing_hit_but_punctuation_is_another_question(tmp_path):
    client = answering()
    http = TestClient(cached_app(tmp_path, client))
    assert ask(http, "Flash point of Borvida?").headers["X-Cache"] == "miss"
    assert ask(http, "  flash   POINT of borvida? ").headers["X-Cache"] == "hit"
    assert ask(http, "Flash point of Borvida").headers["X-Cache"] == "miss"
    assert len(client.seen) == 2


def test_the_entry_expires_after_the_configured_ttl(tmp_path):
    app = cached_app(tmp_path, answering(), cache_ttl_s=600)
    ask(TestClient(app))
    (key,) = cache_keys(app)
    assert 590 <= asyncio.run(app.state.redis.ttl(key)) <= 600


def test_a_prompt_version_change_is_a_miss(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    assert ask(http).headers["X-Cache"] == "miss"
    set_config(app, agent=CONFIG.agent.model_copy(update={"prompt_version": "v5"}))
    assert ask(http).headers["X-Cache"] == "miss"
    assert len(client.seen) == 2 and len(cache_keys(app)) == 2


def test_a_tool_description_change_is_a_miss(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    ask(http)
    set_config(app, tools=CONFIG.tools.model_copy(update={"search_corpus": "v1"}))
    assert ask(http).headers["X-Cache"] == "miss"


def test_a_new_index_build_is_a_miss(tmp_path):
    app = cached_app(tmp_path, answering())
    http = TestClient(app)
    ask(http)
    app.state.services.index_build = "another-build"
    assert ask(http).headers["X-Cache"] == "miss"


# who shares an entry


def test_keys_with_other_groups_get_other_entries(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    assert ask(http, headers=DEMO).headers["X-Cache"] == "miss"  # public
    assert ask(http, headers=EHS).headers["X-Cache"] == "miss"  # public + ehs
    assert ask(http, headers=EHS).headers["X-Cache"] == "hit"
    assert len(client.seen) == 2 and len(cache_keys(app)) == 2


def test_keys_with_the_same_groups_and_no_memory_share_an_entry(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    keys = dict(CONFIG.api.keys)
    keys["ehs-demo"] = keys["ehs-demo"].model_copy(update={"groups": ["public"]})
    set_config(app, api=app.state.services.config.api.model_copy(update={"keys": keys}))
    http = TestClient(app)
    assert ask(http, headers=DEMO).headers["X-Cache"] == "miss"
    hit = ask(http, headers=EHS)
    assert hit.headers["X-Cache"] == "hit"
    assert trace_of(tmp_path, hit.json()["trace_id"])["caller"] == "ehs-demo"


FACT = Entry(
    "answer_language",
    "German",
    "fact",
    {},
    "2026-12-01T00:00:00+00:00",
    "2999-01-01T00:00:00+00:00",
)


def test_a_stored_fact_gives_the_key_its_own_entry(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    ask(http)
    asyncio.run(app.state.redis.hset(Keys("demo").memory, FACT.key, entry_json(FACT)))
    assert ask(http).headers["X-Cache"] == "miss"  # the prompt would show the fact
    assert ask(http, headers=EHS).headers["X-Cache"] == "miss"  # other groups, as before
    assert len(client.seen) == 3


def test_feedback_on_a_hit_works_and_its_correction_makes_the_next_request_miss(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    ask(http)
    hit = ask(http)
    assert hit.headers["X-Cache"] == "hit"
    rated = http.post(
        "/v1/feedback",
        json={
            "trace_id": hit.json()["trace_id"],
            "rating": "down",
            "correction": "Quote the document itself.",
        },
        headers=DEMO,
    )
    assert rated.status_code == 200 and rated.json()["stored"]["action"] == "stored"
    assert ask(http).headers["X-Cache"] == "miss"
    assert "Quote the document itself." in client.seen[-1][0]["content"]


# never cached


def bad_citation() -> ScriptedClient:
    bad = 'The flash point is 12 °C [D999-s-0001 "not seen"].'
    return ScriptedClient([text_turn(bad), text_turn(bad)])


SEARCH = ToolCall("c1", "search_corpus", json.dumps({"query": "flash point acetone"}))
TICKET = ToolCall(
    "c1",
    "create_review_ticket",
    json.dumps({"product_name": "RM 110", "reason": "The label is damaged.", "priority": "high"}),
)
REMEMBER = ToolCall("m1", "remember_fact", json.dumps({"key": "role", "value": "chemist"}))


@pytest.mark.parametrize(
    ("client", "question", "extra", "status"),
    [
        (ScriptedClient([ModelCallError("HTTP 503", 503, 3)]), "Hi", {}, 503),
        (  # the step limit: a partial answer
            ScriptedClient([tool_turn(SEARCH), text_turn("Partial: not checked.")]),
            "Hi",
            {"limits": {"max_steps": 2}},
            200,
        ),
        (bad_citation(), "Hi", {}, 200),
        (  # the search fails (no retriever in these tests): a transient tool status
            ScriptedClient([tool_turn(SEARCH), text_turn("The search is unavailable.")]),
            "Hi",
            {},
            200,
        ),
        (  # a deferred ticket
            ScriptedClient([tool_turn(TICKET), text_turn("The ticket waits.")]),
            "Open a review ticket for RM 110: the label is damaged.",
            {},
            200,
        ),
        (  # a memory write
            ScriptedClient([tool_turn(REMEMBER), text_turn("Noted.")]),
            "I am a chemist",
            {},
            200,
        ),
    ],
    ids=["model_error", "partial", "failed_citations", "tool_failure", "ticket", "memory_write"],
)
def test_these_answers_are_not_stored(tmp_path, client, question, extra, status):
    app = cached_app(tmp_path, client)
    response = TestClient(app).post("/v1/ask", json={"question": question, **extra}, headers=DEMO)
    assert response.status_code == status
    assert cache_keys(app) == []


def test_the_failed_search_is_a_transient_tool_status(tmp_path):
    client = ScriptedClient([tool_turn(SEARCH), text_turn("The search is unavailable.")])
    response = ask(TestClient(cached_app(tmp_path, client)))
    (step,) = trace_of(tmp_path, response.json()["trace_id"])["steps"][:1]
    assert step["tool_results"][0]["status"] == "tool_error"


def test_a_session_request_bypasses_the_cache(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    first = ask(http, session_id="s1")
    second = ask(http, session_id="s1")
    assert [first.headers["X-Cache"], second.headers["X-Cache"]] == ["bypass", "bypass"]
    assert len(client.seen) == 2 and cache_keys(app) == []


def test_a_ttl_of_zero_turns_the_cache_off(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client, cache_ttl_s=0)
    http = TestClient(app)
    assert [ask(http).headers["X-Cache"] for _ in range(2)] == ["bypass", "bypass"]
    assert len(client.seen) == 2 and cache_keys(app) == []


def test_without_an_index_build_the_cache_is_bypassed(tmp_path):
    app = build(tmp_path, answering())  # the lifespan did not record a build
    assert ask(TestClient(app)).headers["X-Cache"] == "bypass"


# Redis failures


def test_a_failed_store_still_returns_the_paid_answer(tmp_path, monkeypatch):
    app = cached_app(tmp_path, answering())
    real_set = app.state.redis.set

    async def broken_set(name, *args, **kwargs):  # only the cache write fails (S4-09 seeds too)
        if name.startswith(KEY_PREFIX):
            raise RedisConnectionError("Redis went away")
        return await real_set(name, *args, **kwargs)

    monkeypatch.setattr(app.state.redis, "set", broken_set)
    response = ask(TestClient(app))
    assert response.status_code == 200 and response.json()["answer"] == ANSWER


def test_a_failed_lookup_is_503_state_unavailable(tmp_path, monkeypatch):
    client = answering()
    app = cached_app(tmp_path, client)

    async def broken_get(*args, **kwargs):
        raise RedisConnectionError("Redis went away")

    monkeypatch.setattr(app.state.redis, "get", broken_get)
    response = ask(TestClient(app, raise_server_exceptions=False))
    assert_envelope(response, 503, "state_unavailable")
    assert client.seen == []


def test_an_unreadable_entry_is_a_miss(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    ask(http)
    (key,) = cache_keys(app)
    asyncio.run(app.state.redis.set(key, json.dumps({"answer": "half an entry"})))
    assert ask(http).headers["X-Cache"] == "miss"
    assert len(client.seen) == 2


# the stream


def stream(http, question: str = "Hi"):
    response = http.post(STREAM, json={"question": question}, headers=DEMO)
    return response, events_of(response.text)


def test_a_streamed_miss_is_stored_and_a_streamed_hit_is_one_done_event(tmp_path):
    client = answering()
    app = cached_app(tmp_path, client)
    http = TestClient(app)
    first, events = stream(http)
    assert first.headers["X-Cache"] == "miss"
    assert terminal(events)[1]["answer"] == ANSWER

    second, events = stream(http)
    assert second.headers["X-Cache"] == "hit"
    assert [kind for kind, _ in events] == ["done"]
    done = events[0][1]
    assert (done["answer"], done["cost_usd"], done["model_calls"]) == (ANSWER, 0.0, 0)
    assert ask(http).headers["X-Cache"] == "hit"  # one cache for both routes
    assert len(client.seen) == 1


# the key and the rules, without the app


def test_normalize_question_keeps_punctuation():
    assert normalize_question("  Flash\tPOINT  of ＢＯＲＶＩＤＡ? ") == "flash point of borvida?"
    assert normalize_question("-17 °C") != normalize_question("17 °C")


def test_the_key_ignores_group_order_and_follows_memory_and_basis():
    basis = cache_basis(CONFIG, BUILD)
    key = cache_key(basis, "Hi", ["public", "ehs"], NO_MEMORY)
    assert key.startswith(KEY_PREFIX)
    assert key == cache_key(basis, "hi", ["ehs", "public"], NO_MEMORY)
    assert key != cache_key(basis, "Hi", ["public"], NO_MEMORY)
    assert key != cache_key(basis, "Hi", ["public", "ehs"], "- answer_language: German")
    other = cache_basis(CONFIG, "another-build")
    assert key != cache_key(other, "Hi", ["public", "ehs"], NO_MEMORY)


def test_the_key_follows_the_search_settings():
    """S4-21: an answer found with other search settings (here 30 rerank candidates instead of
    the configured count) is another answer, so it is not served from the cache."""
    basis = cache_basis(CONFIG, BUILD)
    assert basis["search"]["rerank_candidates"] == CONFIG.reranking.candidates
    key = cache_key(basis, "Hi", ["public"], NO_MEMORY)
    for changed in (
        CONFIG.model_copy(
            update={"reranking": CONFIG.reranking.model_copy(update={"candidates": 30})}
        ),
        CONFIG.model_copy(update={"answer": CONFIG.answer.model_copy(update={"k": 5})}),
        CONFIG.model_copy(update={"search": CONFIG.search.model_copy(update={"rerank": False})}),
    ):
        assert key != cache_key(cache_basis(changed, BUILD), "Hi", ["public"], NO_MEMORY)


def run_with(**changes) -> AgentRun:
    trace = {"model_key": CONFIG.agent.model, "steps": [], "memory": {"writes": []}}
    trace |= changes.pop("trace", {})
    fields = {
        "answer": ANSWER,
        "stop_reason": "answered",
        "partial": False,
        "model_calls": 1,
        "tokens": 10,
        "cost_usd": 0.001,
        "elapsed_s": 1.0,
        "trace": trace,
        "citations": "ok",
    } | changes
    return AgentRun(**fields)


def test_a_plain_answer_is_cacheable_and_each_rule_names_its_reason():
    assert not_cacheable(run_with(), CONFIG) is None
    assert not_cacheable(run_with(citations="none"), CONFIG) is None
    assert not_cacheable(run_with(citations="repaired"), CONFIG) is None
    assert "max_steps" in not_cacheable(run_with(stop_reason="max_steps", partial=True), CONFIG)
    assert "citations" in not_cacheable(run_with(citations="not_checked"), CONFIG)
    fallback = run_with(trace={"model_key": "another-model"})
    assert "primary model" in not_cacheable(fallback, CONFIG)  # S4-15 relies on this
    assert "pending" in not_cacheable(run_with(), CONFIG, pending=[{"action_id": "a"}])
    denied = {"steps": [{"tool_results": [{"name": "lookup_product", "status": "access_denied"}]}]}
    assert not_cacheable(run_with(trace=denied), CONFIG) is None  # follows from the groups

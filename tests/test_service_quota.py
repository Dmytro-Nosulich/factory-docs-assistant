"""Rate limit, daily budget per API key and the shared stage 4 guard, in Redis (S4-09).

No network: a scripted model, fakeredis and a fake MCP server (tests/test_service.py). The
service's clock is moved by hand (`Services.clock`), so a window reset or a new UTC day needs
no waiting. Most tests lower a key's limits in the test config, so a few requests reach them.
"""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factory_docs.config import ApiKeySettings
from factory_docs.models import ModelCallError, ToolCall
from factory_docs.service.errors import ApiError
from factory_docs.service.quota import GUARD_KEY, Guard, Quota, day_of
from factory_docs.service.state import Keys
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.test_service import (
    CONFIG,
    DEMO,
    EHS,
    assert_envelope,
    build,
    fake_redis,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
)
from tests.test_service_cache import cached_app
from tests.test_service_stream import stream, terminal

NOON_45 = datetime(2026, 12, 10, 12, 0, 45, tzinfo=UTC).timestamp()  # 15 s left in its minute
TO_MIDNIGHT_S = 11 * 3600 + 59 * 60 + 15  # from 12:00:45 to 00:00:00 UTC


class Clock:
    def __init__(self, now: float = NOON_45):
        self.now = now

    def __call__(self) -> float:
        return self.now


def keys_with(rpm: int = 20, daily_usd: float = 0.5, name: str = "demo") -> dict:
    """The config's API keys, with one key's limits replaced."""
    limits = {"requests_per_minute": rpm, "daily_usd": daily_usd}
    return CONFIG.api.keys | {name: CONFIG.api.keys[name].model_copy(update=limits)}


def limited_app(tmp_path, client, clock=None, redis=None, rpm=20, daily_usd=0.5, **api):
    app = build(tmp_path, client, redis=redis, keys=keys_with(rpm, daily_usd), **api)
    app.state.services.clock = clock or Clock()
    return app


def costing(cost_usd: float = 0.001) -> ScriptedClient:
    return ScriptedClient([], forever=text_turn("Hello.", cost_usd=cost_usd))


def ask(http, headers=DEMO, question: str = "Hi"):
    return http.post("/v1/ask", json={"question": question}, headers=headers)


def redis_float(app, key: str) -> float:
    return float(asyncio.run(app.state.redis.get(key)) or 0)


def spent_today(app, name: str = "demo") -> float:
    return redis_float(app, Keys(name).spent(day_of(app.state.services.clock())))


# the rate limit


def test_over_the_limit_a_request_is_429_with_retry_after_to_the_end_of_the_window(tmp_path):
    client = costing()
    http = TestClient(limited_app(tmp_path, client, rpm=3))
    assert [ask(http).status_code for _ in range(3)] == [200, 200, 200]
    response = ask(http)
    body = assert_envelope(response, 429, "rate_limited")
    assert response.headers["Retry-After"] == "15"
    assert "3 requests per minute" in body["error"]["message"]
    assert len(client.seen) == 3  # the refused request never reached the model


def test_the_window_resets_in_the_next_minute(tmp_path):
    clock = Clock()
    http = TestClient(limited_app(tmp_path, costing(), clock, rpm=1))
    assert ask(http).status_code == 200
    assert_envelope(ask(http), 429, "rate_limited")
    clock.now += 14  # 12:00:59, still the same window
    assert_envelope(ask(http), 429, "rate_limited")
    clock.now += 1  # 12:01:00
    assert ask(http).status_code == 200


def test_the_stream_is_a_plain_429_before_the_200(tmp_path):
    client = costing()
    app = limited_app(tmp_path, client, rpm=1)
    assert terminal(stream(app)[1])[0] == "done"
    response, events = stream(app)
    assert_envelope(response, 429, "rate_limited")
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["Retry-After"] == "15" and events == []
    assert len(client.seen) == 1


def test_a_bad_request_does_not_use_a_slot(tmp_path):
    http = TestClient(limited_app(tmp_path, costing(), rpm=1))
    long = "x" * (CONFIG.api.max_question_chars + 1)
    assert_envelope(ask(http, question=long), 422, "invalid_request")
    assert ask(http).status_code == 200


def test_feedback_and_action_routes_are_not_rate_limited(tmp_path):
    http = TestClient(limited_app(tmp_path, costing(), rpm=1))
    assert ask(http).status_code == 200
    for _ in range(3):
        response = http.get("/v1/actions/nope", headers=DEMO)
        assert_envelope(response, 404, "action_not_found")


def test_the_counter_key_expires(tmp_path):
    app = limited_app(tmp_path, costing())
    ask(TestClient(app))
    window = int(NOON_45 // 60)
    ttl = asyncio.run(app.state.redis.ttl(Keys("demo").rate(window)))
    assert 0 < ttl <= 120


# the daily budget


def test_over_the_daily_budget_a_key_gets_429_until_midnight_utc(tmp_path):
    clock = Clock()
    client = costing(0.002)
    app = limited_app(tmp_path, client, clock, daily_usd=0.003)
    http = TestClient(app)
    # the cost is added after a request: the second one starts under the budget and ends over it
    assert [ask(http).status_code for _ in range(2)] == [200, 200]
    assert spent_today(app) == pytest.approx(0.004)
    response = ask(http)
    body = assert_envelope(response, 429, "daily_budget_exhausted")
    assert response.headers["Retry-After"] == str(TO_MIDNIGHT_S)
    assert "$0.003" in body["error"]["message"] and "midnight UTC" in body["error"]["message"]
    assert len(client.seen) == 2

    clock.now += TO_MIDNIGHT_S  # 00:00:00 the next day: a new day key
    assert ask(http).status_code == 200
    assert spent_today(app) == pytest.approx(0.002)


def test_the_day_key_expires_after_two_days(tmp_path):
    app = limited_app(tmp_path, costing())
    ask(TestClient(app))
    ttl = asyncio.run(app.state.redis.ttl(Keys("demo").spent(day_of(NOON_45))))
    assert 86400 < ttl <= 2 * 86400


def test_a_model_error_still_costs_what_its_calls_cost(tmp_path):
    search = ToolCall("c1", "search_corpus", json.dumps({"query": "flash point"}))
    client = ScriptedClient(
        [tool_turn(search, cost_usd=0.002), ModelCallError("HTTP 503 from upstream", 503, 3)]
    )
    app = limited_app(tmp_path, client)
    assert_envelope(ask(TestClient(app)), 503, "model_unavailable")
    assert spent_today(app) == pytest.approx(0.002)
    assert redis_float(app, GUARD_KEY) == pytest.approx(0.002)


def test_a_streamed_answer_is_charged(tmp_path):
    app = limited_app(tmp_path, costing(0.003))
    assert terminal(stream(app)[1])[0] == "done"
    assert spent_today(app) == pytest.approx(0.003)


def test_a_cache_hit_uses_a_slot_but_costs_nothing(tmp_path):
    client = costing(0.002)
    app = cached_app(tmp_path, client, keys=keys_with(rpm=2))
    app.state.services.clock = Clock()
    http = TestClient(app)
    first, second = ask(http), ask(http)
    assert (first.headers["X-Cache"], second.headers["X-Cache"]) == ("miss", "hit")
    assert spent_today(app) == pytest.approx(0.002)
    assert_envelope(ask(http), 429, "rate_limited")
    assert len(client.seen) == 1


# keys do not affect each other


def test_one_key_at_its_limits_does_not_stop_another(tmp_path):
    keys = keys_with(rpm=1, daily_usd=0.001) | {
        "ehs-demo": CONFIG.api.keys["ehs-demo"].model_copy(
            update={"requests_per_minute": 1, "daily_usd": 0.001}
        )
    }
    clock = Clock()
    app = build(tmp_path, costing(0.002), keys=keys)
    app.state.services.clock = clock
    http = TestClient(app)
    assert ask(http).status_code == 200
    assert_envelope(ask(http), 429, "rate_limited")
    clock.now += 15  # a new window: demo is now stopped by its budget only
    assert_envelope(ask(http), 429, "daily_budget_exhausted")
    assert ask(http, EHS).status_code == 200
    assert spent_today(app, "ehs-demo") == pytest.approx(0.002)
    assert spent_today(app) == pytest.approx(0.002)


# the stage 4 guard, shared through Redis


def test_two_processes_share_the_guard(tmp_path):
    """Two apps on one Redis stand for the API and the S4-10 worker."""
    redis = fake_redis()
    api = limited_app(tmp_path / "a", costing(0.002), redis=redis, stop_at_usd=0.003)
    worker = limited_app(tmp_path / "b", costing(0.002), redis=redis, stop_at_usd=0.003)
    assert ask(TestClient(api)).status_code == 200
    assert ask(TestClient(worker)).status_code == 200
    response = ask(TestClient(api))
    assert_envelope(response, 503, "budget_exhausted")
    assert "Retry-After" not in response.headers  # waiting does not help
    assert TestClient(worker).get("/readyz").json()["checks"]["budget"] is False
    assert redis_float(api, GUARD_KEY) == pytest.approx(0.004)


def write_log(tmp_path, name: str, cost_usd: float) -> None:
    traces = tmp_path / "service" / "traces"
    traces.mkdir(parents=True, exist_ok=True)
    record = {"totals": {"cost_usd": cost_usd}}
    (traces / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def test_the_guard_is_seeded_from_the_logs_only_when_redis_has_no_total(tmp_path):
    write_log(tmp_path, "old", 0.001)
    app = limited_app(tmp_path, costing(0.002), stop_at_usd=0.5)
    http = TestClient(app)
    assert ask(http).status_code == 200
    assert redis_float(app, GUARD_KEY) == pytest.approx(0.001 + 0.002)

    write_log(tmp_path, "big", 1.0)  # not read again while Redis has a total
    assert ask(http).status_code == 200
    asyncio.run(app.state.redis.delete(GUARD_KEY))  # a Redis that lost its data
    assert_envelope(ask(http), 503, "budget_exhausted")


# Quota itself, as the S4-10 worker will call it


def quota(redis, rpm: int = 2, daily_usd: float = 0.01, clock=None) -> Quota:
    limits = ApiKeySettings(groups=["public"], requests_per_minute=rpm, daily_usd=daily_usd)
    guard = Guard(redis, 5.0, Path("/nonexistent"))  # no logs: the guard starts at $0
    return Quota(redis, "demo", limits, guard, clock or Clock())


def code_of(coroutine) -> str | None:
    try:
        asyncio.run(coroutine)
    except ApiError as e:
        return e.code
    return None


def test_a_job_of_n_questions_takes_n_slots():
    redis = fake_redis()
    q = quota(redis, rpm=3)
    assert code_of(q.admit(n=2)) is None
    assert code_of(q.admit(n=2)) == "rate_limited"  # 4 > 3


def test_admit_with_n_zero_checks_the_budgets_only():
    redis = fake_redis()
    q = quota(redis, rpm=1, daily_usd=0.01)
    assert code_of(q.admit()) is None
    assert code_of(q.admit(n=0)) is None  # the window is full, but n=0 takes no slot
    asyncio.run(q.charge(0.01))
    assert code_of(q.admit(n=0)) == "daily_budget_exhausted"


def test_a_zero_cost_is_not_written():
    redis = fake_redis()
    asyncio.run(quota(redis).charge(0.0))
    assert asyncio.run(redis.get(Keys("demo").spent(day_of(NOON_45)))) is None

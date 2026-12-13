"""The FastAPI service (S4-05): routes, schemas, API keys, errors and the lifespan.

No network and no model call: the model client, the retriever, Redis and the MCP server start
are replaced with `app.dependency_overrides` (a scripted model, no retriever, fakeredis, a fake
server), and every file the service writes goes to tmp_path through a test config.
"""

import json
import tomllib
from contextlib import contextmanager

import fakeredis
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

import factory_docs.agent_request as agent_request
import factory_docs.service.app as service_app
from factory_docs.config import CONFIG as CONFIG_PATH
from factory_docs.config import Config, load_config
from factory_docs.mcp_client import McpStartError
from factory_docs.models import ModelCallError, ToolCall
from factory_docs.retriever import IndexNotReady
from factory_docs.service.app import (
    create_app,
    get_mcp_connect,
    get_model_client,
    get_redis,
    get_retriever,
)
from factory_docs.service.auth import PLACEHOLDER, ApiKeyError, KeyRing, parse_api_keys
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn

CONFIG = load_config()
KEYS = {"demo": "d" * 32, "ehs-demo": "e" * 32}
DEMO = {"X-API-Key": KEYS["demo"]}
EHS = {"X-API-Key": KEYS["ehs-demo"]}


class FakeConnection:
    """Stands in for McpConnection: lists no tools and records the groups it was started with."""

    started: list[list[str]] = []

    def __init__(self, config, groups):
        self.groups = list(groups)
        self.tools = []

    async def __aenter__(self):
        FakeConnection.started.append(self.groups)
        return self

    async def __aexit__(self, *exc):
        return None

    def info(self, used):
        return {"server": "fake", "version": "0", "start_s": 0.0, "tools_used": list(used)}


class DeadServer(FakeConnection):
    async def __aenter__(self):
        raise McpStartError("sds-registry exited with code 1 at /some/internal/path")


@pytest.fixture(autouse=True)
def no_mcp_tools(monkeypatch):
    monkeypatch.setattr(agent_request, "mcp_agent_tools", lambda connection, allowed: [])
    FakeConnection.started = []


def service_config(tmp_path, registry: str | None = None, **api) -> Config:
    """The repo config with every service path under tmp_path (absolute: ROOT / path keeps it)."""
    service = tmp_path / "service"
    paths = {
        "results_dir": str(service),
        "traces_dir": str(service / "traces"),
        "outbox": str(service / "outbox.jsonl"),
        "feedback_log": str(service / "feedback.jsonl"),
    }
    update = {"api": CONFIG.api.model_copy(update=paths | api)}
    if registry is not None:
        update["registry"] = CONFIG.registry.model_copy(update={"database": registry})
    return CONFIG.model_copy(update=update)


def fake_redis():
    """An in-memory Redis of its own (S4-07), as the service's client sees it."""
    return fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)


def build(tmp_path, client=None, connect=FakeConnection, retriever=True, redis=None, **api):
    """An app with a scripted model, no retriever, fakeredis and a fake MCP server; the lifespan
    is not run (TestClient is not entered), so nothing heavy is opened. `app.state.redis` is the
    fake Redis, for tests that look inside."""
    app = create_app(service_config(tmp_path, **api), KEYS)
    if client is not None:
        app.dependency_overrides[get_model_client] = lambda: client
    if retriever:
        app.dependency_overrides[get_retriever] = lambda: None
    redis = redis or fake_redis()
    app.state.redis = redis
    app.dependency_overrides[get_redis] = lambda: redis
    app.dependency_overrides[get_mcp_connect] = lambda: connect
    return app


def trace_of(tmp_path, trace_id: str) -> dict:
    path = tmp_path / "service" / "traces" / f"{trace_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def assert_envelope(response, status: int, code: str) -> dict:
    assert response.status_code == status
    body = response.json()
    assert body["error"]["code"] == code
    assert body["trace_id"] == response.headers["X-Trace-Id"]
    assert len(body["trace_id"]) == 32
    return body


# 200


def test_an_answer_comes_back_with_its_trace_id_and_trace(tmp_path):
    client = ScriptedClient([text_turn("Hello, I answer from the SDS corpus.", cost_usd=0.001)])
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask", json={"question": "Hi!"}, headers=DEMO
    )
    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == "Hello, I answer from the SDS corpus."
    assert body["stop_reason"] == "answered" and body["partial"] is False
    assert body["citations"] == "none" and body["model_calls"] == 1
    assert body["cost_usd"] == pytest.approx(0.001) and body["tokens"] == 15
    assert body["trace_id"] == response.headers["X-Trace-Id"]
    trace = trace_of(tmp_path, body["trace_id"])
    assert trace["question"] == "Hi!" and trace["answer"] == body["answer"]


def test_the_question_is_stripped_before_the_agent_sees_it(tmp_path):
    client = ScriptedClient([text_turn("Hi.")])
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask", json={"question": "  Hi!\n"}, headers=DEMO
    )
    assert response.status_code == 200
    assert trace_of(tmp_path, response.json()["trace_id"])["question"] == "Hi!"


def test_the_keys_groups_start_the_mcp_server_and_reach_the_trace(tmp_path):
    client = ScriptedClient([], forever=text_turn("Hi."))
    http = TestClient(build(tmp_path, client))
    ids = [
        http.post("/v1/ask", json={"question": "Hi"}, headers=h).json()["trace_id"]
        for h in (DEMO, EHS)
    ]
    assert FakeConnection.started == [["public"], ["public", "ehs"]]
    assert [trace_of(tmp_path, i)["caller_groups"] for i in ids] == [["public"], ["public", "ehs"]]


def test_a_ticket_waits_for_a_confirm_through_the_api(tmp_path):
    """S4-07 (decision 39): the request defers the ticket; nothing is written until a confirm
    (tests/test_service_actions.py)."""
    args = json.dumps({"product_name": "RM 110", "reason": "check the flash point"})
    call = ToolCall("c1", "create_review_ticket", args)
    client = ScriptedClient([tool_turn(call), text_turn("The ticket waits for your confirm.")])
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask", json={"question": "Open a review ticket for RM 110."}, headers=DEMO
    )
    assert response.status_code == 200
    pending = response.json()["pending_actions"]
    assert [a["product_name"] for a in pending] == ["RM 110"]
    trace = trace_of(tmp_path, response.json()["trace_id"])
    assert trace["confirm_policy"] == "defer"
    assert trace["caller"] == "demo"
    assert [a["action"] for a in trace["actions"]] == ["deferred"]
    assert not (tmp_path / "service" / "outbox.jsonl").exists()


# 401


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-API-Key": ""}, {"X-API-Key": "wrong" * 8}, {"X-API-Key": KEYS["demo"][:-1]}],
    ids=["missing", "empty", "wrong", "prefix"],
)
def test_a_request_without_a_valid_key_is_401_and_reaches_no_model(tmp_path, headers):
    client = ScriptedClient([])
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask", json={"question": "Hi"}, headers=headers
    )
    body = assert_envelope(response, 401, "unauthorized")
    assert KEYS["demo"] not in json.dumps(body)
    assert client.seen == []


def test_auth_comes_before_the_body_check(tmp_path):
    response = TestClient(build(tmp_path, ScriptedClient([]))).post("/v1/ask", json={})
    assert_envelope(response, 401, "unauthorized")


# 422


@pytest.mark.parametrize(
    "kwargs",
    [
        {"json": {}},
        {"json": {"question": ""}},
        {"json": {"question": "   \n"}},
        {"json": {"question": 5}},
        {"json": {"question": "Hi", "groups": ["ehs"]}},
        {"json": ["Hi"]},
        {"content": b"question=Hi", "headers": {"Content-Type": "application/json"}},
    ],
    ids=["missing", "empty", "blank", "not-a-string", "extra-field", "a-list", "not-json"],
)
def test_a_bad_request_is_422_with_the_envelope(tmp_path, kwargs):
    client = ScriptedClient([])
    headers = DEMO | kwargs.pop("headers", {})
    response = TestClient(build(tmp_path, client)).post("/v1/ask", headers=headers, **kwargs)
    body = assert_envelope(response, 422, "invalid_request")
    assert body["error"]["details"] and all(
        "loc" in d and "type" in d for d in body["error"]["details"]
    )
    assert client.seen == []


def test_a_question_over_the_limit_is_422(tmp_path):
    client = ScriptedClient([])
    app = build(tmp_path, client, max_question_chars=10)
    response = TestClient(app).post("/v1/ask", json={"question": "x" * 11}, headers=DEMO)
    body = assert_envelope(response, 422, "invalid_request")
    assert body["error"]["details"][0]["type"] == "string_too_long"
    assert client.seen == []


def test_the_details_never_echo_the_input(tmp_path):
    response = TestClient(build(tmp_path, ScriptedClient([]))).post(
        "/v1/ask", json={"question": "Hi", "phone": "+380501234567"}, headers=DEMO
    )
    assert_envelope(response, 422, "invalid_request")
    assert "+380501234567" not in response.text


# 503


def test_a_model_error_is_a_structured_503_with_retry_after_and_a_trace(tmp_path):
    client = ScriptedClient([ModelCallError("HTTP 503 from upstream-provider-x", 503, 3)])
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask", json={"question": "Hi"}, headers=DEMO
    )
    body = assert_envelope(response, 503, "model_unavailable")
    assert response.headers["Retry-After"] == str(CONFIG.api.retry_after_s)
    assert "upstream-provider-x" not in response.text and "Traceback" not in response.text
    trace = trace_of(tmp_path, body["trace_id"])
    assert trace["stop_reason"] == "model_error" and "upstream-provider-x" in trace["error"]


def test_an_mcp_server_that_does_not_start_is_503(tmp_path):
    client = ScriptedClient([])
    app = build(tmp_path, client, connect=DeadServer)
    response = TestClient(app).post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
    assert_envelope(response, 503, "tool_unavailable")
    assert "internal/path" not in response.text
    assert response.headers["Retry-After"] == str(CONFIG.api.retry_after_s)


def test_without_an_index_the_request_is_503(tmp_path):
    app = build(tmp_path, ScriptedClient([]), retriever=False)
    response = TestClient(app).post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
    assert_envelope(response, 503, "index_not_ready")


def test_before_the_lifespan_has_opened_the_client_the_request_is_503(tmp_path):
    app = build(tmp_path, client=None)
    response = TestClient(app).post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
    assert_envelope(response, 503, "not_ready")


def test_the_guard_stops_requests_once_the_service_logs_cost_its_limit(tmp_path):
    client = ScriptedClient([], forever=text_turn("Hi.", cost_usd=0.002))
    http = TestClient(build(tmp_path, client, stop_at_usd=0.003))
    assert http.post("/v1/ask", json={"question": "Hi"}, headers=DEMO).status_code == 200
    assert http.post("/v1/ask", json={"question": "Hi"}, headers=DEMO).status_code == 200
    response = http.post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
    assert_envelope(response, 503, "budget_exhausted")
    assert len(client.seen) == 2


# 500 and other errors


def test_an_unexpected_error_is_a_500_envelope_without_the_traceback(tmp_path):
    def broken():
        raise RuntimeError("boom at /Users/someone/secret.py")

    app = build(tmp_path, ScriptedClient([]))
    app.dependency_overrides[get_mcp_connect] = broken
    response = TestClient(app, raise_server_exceptions=False).post(
        "/v1/ask", json={"question": "Hi"}, headers=DEMO
    )
    assert_envelope(response, 500, "internal_error")
    assert "boom" not in response.text and "Traceback" not in response.text


def test_unknown_paths_and_methods_get_the_envelope(tmp_path):
    http = TestClient(build(tmp_path, ScriptedClient([])))
    assert_envelope(http.get("/v1/nothing"), 404, "not_found")
    assert_envelope(http.get("/v1/ask", headers=DEMO), 405, "method_not_allowed")


# probes


def test_healthz_needs_no_key_and_readyz_lists_what_is_missing(tmp_path):
    http = TestClient(build(tmp_path, ScriptedClient([])))
    health = http.get("/healthz")
    assert health.status_code == 200 and health.json()["status"] == "ok"
    ready = http.get("/readyz")
    assert ready.status_code == 503
    assert ready.json()["status"] == "not_ready"
    assert ready.json()["checks"]["started"] is False and ready.json()["checks"]["index"] is False


# lifespan


class Opened:
    def __init__(self):
        self.opened = 0
        self.closed = 0
        self.url = None
        self.keys: list[str] = []
        self.hooks: list = []


@pytest.fixture
def lifespan_parts(monkeypatch, tmp_path):
    """The lifespan's client and retriever factories, replaced with counters."""
    client_count, retriever_count = Opened(), Opened()
    scripted = ScriptedClient([], forever=text_turn("Hi.", cost_usd=0.001))

    class ClientContext:
        async def __aenter__(self):
            client_count.opened += 1
            return scripted

        async def __aexit__(self, *exc):
            client_count.closed += 1

    @contextmanager
    def fake_retriever(config, url=None):
        retriever_count.opened += 1
        retriever_count.url = url
        try:
            yield object()
        finally:
            retriever_count.closed += 1

    def fake_client(key, config, transport=None, on_attempt_error=None):
        client_count.keys.append(key)  # S4-15: the primary, then the fallback
        client_count.hooks.append(on_attempt_error)  # S4-17: each client reports its attempts
        return ClientContext()

    monkeypatch.setattr(service_app, "make_async_client", fake_client)
    monkeypatch.setattr(service_app, "open_retriever", fake_retriever)
    monkeypatch.setattr(service_app, "open_redis", lambda config: fake_redis())
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    registry = tmp_path / "registry.sqlite"
    registry.write_bytes(b"")
    return client_count, retriever_count, str(registry)


def lifespan_app(tmp_path, registry: str) -> "service_app.FastAPI":
    app = create_app(service_config(tmp_path, registry=registry), KEYS)
    app.dependency_overrides[get_mcp_connect] = lambda: FakeConnection
    return app


def test_the_lifespan_opens_the_client_and_retriever_once_and_closes_them(tmp_path, lifespan_parts):
    client_count, retriever_count, registry = lifespan_parts
    with TestClient(lifespan_app(tmp_path, registry)) as http:
        assert http.get("/readyz").json() == {
            "status": "ok",
            "checks": {
                "started": True,
                "index": True,
                "registry": True,
                "model_key": True,
                "budget": True,
                "redis": True,
            },
        }
        for _ in range(3):
            assert http.post("/v1/ask", json={"question": "Hi"}, headers=DEMO).status_code == 200
        # one client per model (S4-15: the primary and the fallback), each opened once
        assert client_count.keys == [CONFIG.agent.model, CONFIG.fallback.model]
        assert all(callable(hook) for hook in client_count.hooks)  # S4-17: attempts counted
        assert (client_count.opened, retriever_count.opened) == (2, 1)
        assert (client_count.closed, retriever_count.closed) == (0, 0)
    assert (client_count.closed, retriever_count.closed) == (2, 1)


@pytest.mark.parametrize("env_url", [None, "http://qdrant:6333"])
def test_the_lifespan_searches_the_qdrant_server_named_in_qdrant_url(
    tmp_path, lifespan_parts, monkeypatch, env_url
):
    """S4-11: compose sets QDRANT_URL; without it (and [index] url empty) the store is local."""
    _, retriever_count, registry = lifespan_parts
    if env_url:
        monkeypatch.setenv("QDRANT_URL", env_url)
    else:
        monkeypatch.delenv("QDRANT_URL", raising=False)
    with TestClient(lifespan_app(tmp_path, registry)):
        pass
    assert retriever_count.url == env_url


def test_a_missing_index_does_not_stop_the_service(tmp_path, lifespan_parts, monkeypatch):
    _, _, registry = lifespan_parts

    @contextmanager
    def no_index(config, url=None):
        raise IndexNotReady("No index at data/index/qdrant; run `make index` first")
        yield

    monkeypatch.setattr(service_app, "open_retriever", no_index)
    with TestClient(lifespan_app(tmp_path, registry)) as http:
        ready = http.get("/readyz")
        assert ready.status_code == 503 and ready.json()["checks"]["index"] is False
        response = http.post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
        assert_envelope(response, 503, "index_not_ready")


def test_the_guard_counts_the_service_logs_already_on_disk(tmp_path, lifespan_parts):
    _, _, registry = lifespan_parts
    old = tmp_path / "service" / "traces" / "old.json"
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"totals": {"cost_usd": CONFIG.api.stop_at_usd}}), encoding="utf-8")
    with TestClient(lifespan_app(tmp_path, registry)) as http:
        assert http.get("/readyz").json()["checks"]["budget"] is False
        response = http.post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
        assert_envelope(response, 503, "budget_exhausted")


# API keys


def test_api_keys_are_parsed_and_matched():
    keys = parse_api_keys(f" demo:{'a' * 30} , ehs-demo:{'b' * 30},", CONFIG)
    assert keys == {"demo": "a" * 30, "ehs-demo": "b" * 30}
    ring = KeyRing(keys)
    assert ring.match("b" * 30) == "ehs-demo"
    assert ring.match("a" * 29) is None and ring.match("") is None and ring.match(None) is None


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("", "not set"),
        (" , ", "not set"),
        ("demo", "not name:secret"),
        ("demo:", "not name:secret"),
        (f":{'a' * 30}", "not name:secret"),
        (f"nobody:{'a' * 30}", r"no \[api\.keys\.nobody\] table"),
        (f"demo:{'a' * 30},demo:{'b' * 30}", "given twice"),
        (f"demo:{PLACEHOLDER}", "placeholder"),
        ("demo:short-secret", "shorter than 24"),
        (f"demo:{'a' * 30},ehs-demo:{'a' * 30}", "same secret"),
    ],
)
def test_bad_api_keys_stop_the_service_without_showing_a_secret(text, error):
    with pytest.raises(ApiKeyError, match=error) as caught:
        parse_api_keys(text, CONFIG)
    assert "a" * 30 not in str(caught.value) and "short-secret" not in str(caught.value)


def test_create_app_reads_api_keys_from_the_environment(monkeypatch):
    monkeypatch.setattr(service_app, "load_env", lambda: None)  # not the real .env
    monkeypatch.setenv("API_KEYS", f"demo:{PLACEHOLDER}")
    with pytest.raises(ApiKeyError, match="placeholder"):
        create_app(CONFIG)


def test_every_configured_key_has_known_groups():
    assert CONFIG.api.keys["demo"].groups == ["public"]
    assert set(CONFIG.api.keys["ehs-demo"].groups) == {"public", "ehs"}
    data = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    data["api"]["keys"]["demo"]["groups"] = ["finance"]
    with pytest.raises(ValidationError, match="unknown groups"):
        Config.model_validate(data)


# Redis (S4-07)


def down_redis():
    """A fake Redis whose server is unreachable: every command raises ConnectionError."""
    server = fakeredis.FakeServer()
    server.connected = False
    return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)


def test_readyz_says_when_redis_is_down(tmp_path):
    http = TestClient(build(tmp_path, ScriptedClient([]), redis=down_redis()))
    ready = http.get("/readyz")
    assert ready.status_code == 503 and ready.json()["checks"]["redis"] is False


def test_a_request_with_redis_down_is_a_structured_503(tmp_path):
    client = ScriptedClient([])
    http = TestClient(build(tmp_path, client, redis=down_redis()), raise_server_exceptions=False)
    for body in ({"question": "Hi"}, {"question": "Hi", "session_id": "s1"}):
        response = http.post("/v1/ask", json=body, headers=DEMO)
        assert_envelope(response, 503, "state_unavailable")
        assert response.headers["Retry-After"] == str(CONFIG.api.retry_after_s)
    assert client.seen == []  # memory is read before the first model call


def test_a_stream_with_redis_down_is_a_plain_503_before_the_200(tmp_path):
    """The rate limit and the budgets are read from Redis before the stream starts (S4-09)."""
    client = ScriptedClient([])
    http = TestClient(build(tmp_path, client, redis=down_redis()))
    response = http.post("/v1/ask/stream", json={"question": "Hi"}, headers=DEMO)
    assert_envelope(response, 503, "state_unavailable")
    assert response.headers["Retry-After"] == str(CONFIG.api.retry_after_s)
    assert client.seen == []


class MemoryDownRedis(fakeredis.FakeAsyncRedis):
    """Answers the quota's commands, then fails when the agent reads long-term memory."""

    async def hgetall(self, name):
        raise RedisConnectionError("Redis went away")


def test_a_redis_failure_after_the_200_ends_the_stream_with_a_state_error_event(tmp_path):
    redis = MemoryDownRedis(server=fakeredis.FakeServer(), decode_responses=True)
    http = TestClient(build(tmp_path, ScriptedClient([]), redis=redis))
    response = http.post("/v1/ask/stream", json={"question": "Hi"}, headers=DEMO)
    assert response.status_code == 200
    assert "event: error" in response.text and '"state_unavailable"' in response.text
    assert "Traceback" not in response.text


def test_the_session_lock_must_outlive_a_request():
    api = CONFIG.api.model_dump() | {"session_lock_ttl_s": int(CONFIG.agent.request_timeout_s)}
    with pytest.raises(ValidationError, match="session_lock_ttl_s"):
        Config.model_validate(CONFIG.model_dump() | {"api": api})


def test_redis_url_comes_from_the_environment_first(monkeypatch):
    from factory_docs.service.state import redis_url

    monkeypatch.delenv("REDIS_URL", raising=False)
    assert redis_url(CONFIG) == CONFIG.api.redis_url
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    assert redis_url(CONFIG) == "redis://redis:6379/0"

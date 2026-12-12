"""The SSE route `POST /v1/ask/stream` (S4-06): the event sequence, the terminal event, the
output checks in `done`, errors before and after the 200, and a client disconnect.

No network and no model call: a scripted model, no retriever and a fake MCP server, as in
test_service.py. The disconnect test calls the app as raw ASGI, so it can send `http.disconnect`
in the middle of the stream, as uvicorn does when the client goes away.
"""

import asyncio
import json
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from factory_docs.agent import logs_under, spent_in
from factory_docs.agent_citations import flag_line
from factory_docs.models import ModelCallError, ToolCall
from factory_docs.service.app import get_mcp_connect
from factory_docs.service.quota import GUARD_KEY, day_of
from factory_docs.service.state import Keys
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.test_service import (
    CONFIG,
    DEMO,
    KEYS,
    DeadServer,
    assert_envelope,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
    trace_of,
)

STREAM = "/v1/ask/stream"


async def spent_in_redis(app, key: str = "demo") -> tuple[float, float]:
    """What Redis counted (S4-09): the key's spend today and the stage 4 guard total."""
    redis = app.state.redis
    day = await redis.get(Keys(key).spent(day_of(time.time())))
    return float(day or 0), float(await redis.get(GUARD_KEY) or 0)


def spent_on(app, key: str = "demo") -> tuple[float, float]:
    return asyncio.run(spent_in_redis(app, key))


TICKET = ToolCall(
    "c1",
    "create_review_ticket",
    json.dumps({"product_name": "RM 110", "reason": "check the flash point"}),
)


def events_of(text: str) -> list[tuple[str, dict]]:
    """The (event, data) pairs of an SSE body; every event must have both lines."""
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        assert set(lines) == {"event", "data"}, block
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def stream(app, question: str = "Hi", headers=DEMO):
    response = TestClient(app, raise_server_exceptions=False).post(
        STREAM, json={"question": question}, headers=headers
    )
    return response, events_of(response.text) if response.status_code == 200 else []


def terminal(events) -> tuple[str, dict]:
    kinds = [k for k, _ in events]
    assert kinds.count("done") + kinds.count("error") == 1, kinds
    assert kinds[-1] in ("done", "error"), kinds
    return events[-1]


# the event sequence


def test_steps_tools_and_tokens_arrive_before_done(tmp_path):
    answer = "The ticket waits for your confirmation."
    client = ScriptedClient([tool_turn(TICKET, cost_usd=0.001), text_turn(answer, cost_usd=0.002)])
    response, events = stream(build(tmp_path, client), "Open a review ticket for RM 110.")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    kinds = [k for k, _ in events]
    first_token = kinds.index("token")
    assert kinds[:first_token] == ["step", "tool", "step"]
    assert set(kinds[first_token:-1]) == {"token"} and kinds[-1] == "done"
    assert events[0][1] == {"step": 1, "kind": "tool_step"}
    tool = events[1][1]
    assert (tool["step"], tool["name"], tool["status"]) == (1, "create_review_ticket", "ok")
    assert set(tool) == {"step", "name", "status", "duration_s"}  # no tool content
    tokens = [d for k, d in events if k == "token"]
    assert len(tokens) > 1 and {(d["step"], d["kind"]) for d in tokens} == {(2, "tool_step")}
    assert "".join(d["text"] for d in tokens) == answer

    _, done = terminal(events)
    assert done["answer"] == answer and done["stop_reason"] == "answered"
    assert done["guardrails"] == {
        "citations": "none",
        "flag": None,
        "blocked": False,
        "pii_masked": {},
        "input_rules": [],
        "documents_flagged": [],
        "output_reasons": [],
    }
    assert done["model_calls"] == 2 and done["cost_usd"] == pytest.approx(0.003)
    assert done["trace_id"] == response.headers["X-Trace-Id"]
    assert [a["product_name"] for a in done["pending_actions"]] == ["RM 110"]  # S4-07
    trace = trace_of(tmp_path, done["trace_id"])
    assert trace["answer"] == answer and trace["actions"][0]["action"] == "deferred"
    assert not (tmp_path / "service" / "outbox.jsonl").exists()


def test_no_usage_event_reaches_the_client(tmp_path):
    _, events = stream(build(tmp_path, ScriptedClient([text_turn("Hello.")])))
    assert {k for k, _ in events} == {"step", "token", "done"}


def test_done_has_the_repaired_answer_and_the_tokens_show_both(tmp_path):
    bad = 'The flash point is 12 °C [D999-s-0001 "not seen"].'
    good = "I found no source for the flash point."
    client = ScriptedClient([text_turn(bad), text_turn(good)])
    _, events = stream(build(tmp_path, client))

    by_kind: dict[str, str] = {}
    for kind, data in events:
        if kind == "token":
            by_kind[data["kind"]] = by_kind.get(data["kind"], "") + data["text"]
    assert by_kind == {"tool_step": bad, "repair": good}  # tokens are provisional
    _, done = terminal(events)
    assert done["answer"] == good and done["citations"] == "repaired"
    assert done["guardrails"] == {
        "citations": "repaired",
        "flag": None,
        "blocked": False,
        "pii_masked": {},
        "input_rules": [],
        "documents_flagged": [],
        "output_reasons": [],
    }


def test_failed_citations_are_flagged_in_the_guardrails_and_the_answer(tmp_path):
    bad = 'The flash point is 12 °C [D999-s-0001 "not seen"].'
    client = ScriptedClient([text_turn(bad), text_turn(bad)])
    _, events = stream(build(tmp_path, client))

    _, done = terminal(events)
    guardrails = done["guardrails"]
    assert guardrails["citations"] == "failed" and guardrails["blocked"] is False
    errors = trace_of(tmp_path, done["trace_id"])["citations"]["first"]["errors"]
    assert guardrails["flag"] == flag_line(errors)
    assert done["answer"] == f"{bad}\n\n{guardrails['flag']}"


def test_the_json_route_carries_the_same_guardrails(tmp_path):
    bad = 'The flash point is 12 °C [D999-s-0001 "not seen"].'
    client = ScriptedClient([text_turn(bad), text_turn(bad)])
    body = (
        TestClient(build(tmp_path, client))
        .post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
        .json()
    )
    assert body["guardrails"]["citations"] == "failed"
    assert body["answer"].endswith(body["guardrails"]["flag"])


# errors after the 200: an `error` event


def test_a_model_error_mid_stream_is_an_error_event_with_retry_after(tmp_path):
    client = ScriptedClient(
        [tool_turn(TICKET, cost_usd=0.002), ModelCallError("HTTP 503 from upstream-x", 503, 3)]
    )
    app = build(tmp_path, client)
    response, events = stream(app)

    assert response.status_code == 200
    assert [k for k, _ in events][:3] == ["step", "tool", "step"]
    kind, error = terminal(events)
    assert kind == "error"
    assert error["error"]["code"] == "model_unavailable"
    assert error["retry_after_s"] == CONFIG.api.retry_after_s
    assert error["trace_id"] == response.headers["X-Trace-Id"]
    assert "upstream-x" not in response.text
    assert trace_of(tmp_path, error["trace_id"])["stop_reason"] == "model_error"
    assert spent_on(app) == (pytest.approx(0.002), pytest.approx(0.002))


def test_an_mcp_server_that_does_not_start_is_an_error_event(tmp_path):
    response, events = stream(build(tmp_path, ScriptedClient([]), connect=DeadServer))
    assert response.status_code == 200
    assert events == [("error", events[0][1])]
    assert events[0][1]["error"]["code"] == "tool_unavailable"
    assert events[0][1]["retry_after_s"] == CONFIG.api.retry_after_s
    assert "internal/path" not in response.text


def test_an_unexpected_error_is_an_error_event_without_the_traceback(tmp_path):
    class Broken:
        def __init__(self, config, groups):
            pass

        async def __aenter__(self):
            raise RuntimeError("boom at /Users/someone/secret.py")

        async def __aexit__(self, *exc):
            return None

    app = build(tmp_path, ScriptedClient([]), connect=Broken)
    response, events = stream(app)
    kind, error = terminal(events)
    assert kind == "error" and error["error"]["code"] == "internal_error"
    assert error["retry_after_s"] is None
    assert "boom" not in response.text and "Traceback" not in response.text
    trace = trace_of(tmp_path, error["trace_id"])
    assert trace["kind"] == "agent_trace_stopped" and trace["stop_reason"] == "internal_error"


# errors before the 200: plain HTTP, as /v1/ask


def test_a_missing_key_is_a_401_envelope_not_a_stream(tmp_path):
    client = ScriptedClient([])
    response, _ = stream(build(tmp_path, client), headers={})
    assert_envelope(response, 401, "unauthorized")
    assert response.headers["content-type"].startswith("application/json")
    assert client.seen == []


def test_a_bad_body_and_a_long_question_are_422(tmp_path):
    http = TestClient(build(tmp_path, ScriptedClient([])))
    assert_envelope(http.post(STREAM, json={"question": ""}, headers=DEMO), 422, "invalid_request")
    long = "x" * (CONFIG.api.max_question_chars + 1)
    response = http.post(STREAM, json={"question": long}, headers=DEMO)
    assert_envelope(response, 422, "invalid_request")


def test_the_guard_stops_streams_before_the_200(tmp_path):
    client = ScriptedClient([], forever=text_turn("Hi.", cost_usd=0.002))
    app = build(tmp_path, client, stop_at_usd=0.003)
    assert stream(app)[0].status_code == 200
    assert stream(app)[0].status_code == 200
    response, _ = stream(app)
    assert_envelope(response, 503, "budget_exhausted")
    assert len(client.seen) == 2


def test_without_an_index_the_stream_is_503(tmp_path):
    response, _ = stream(build(tmp_path, ScriptedClient([]), retriever=False))
    assert_envelope(response, 503, "index_not_ready")


# a client disconnect


class HangsOnSecondCall:
    """Streams a first turn (text, then a tool call), then hangs on the second call until it is
    cancelled."""

    def __init__(self, first):
        self.first = first
        self.calls = 0
        self.cancelled = False

    async def chat_with_tools(
        self, messages, tools, tool_choice="auto", *, stream=False, on_token=None
    ):
        self.calls += 1
        if self.calls == 1:
            for piece in ("Let me ", "check."):
                await on_token(piece)
            return self.first
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("the second call was not cancelled")


def asgi_request(path: str, body: bytes, key: str) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},  # what uvicorn reports
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"x-api-key", key.encode()),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }


@pytest.mark.anyio
async def test_a_client_disconnect_cancels_the_request_and_saves_what_it_cost(tmp_path):
    first = tool_turn(TICKET, cost_usd=0.002)
    first = replace(first, response=replace(first.response, content="Let me check."))
    client = HangsOnSecondCall(first)
    app = build(tmp_path, client)

    body = json.dumps({"question": "Open a review ticket for RM 110."}).encode()
    sent: list[dict] = []
    tool_sent = asyncio.Event()
    asked = 0

    async def receive():
        nonlocal asked
        asked += 1
        if asked == 1:
            return {"type": "http.request", "body": body, "more_body": False}
        await tool_sent.wait()  # the client goes away once it has seen the tool result
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and b"event: tool" in message.get("body", b""):
            tool_sent.set()

    scope = asgi_request(STREAM, body, KEYS["demo"])
    await asyncio.wait_for(app(scope, receive, send), timeout=10)

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 200
    trace_id = dict(start["headers"])[b"x-trace-id"].decode()
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    kinds = [k for k, _ in events_of(text.decode())]
    assert "done" not in kinds and "error" not in kinds
    assert client.calls == 2 and client.cancelled

    trace = trace_of(tmp_path, trace_id)
    assert trace["kind"] == "agent_trace_stopped" and trace["stop_reason"] == "cancelled"
    assert trace["trace_id"] == trace_id and trace["caller_groups"] == ["public"]
    assert trace["totals"]["model_calls"] == 1
    assert trace["totals"]["cost_usd"] == pytest.approx(0.002)
    assert trace["totals"]["tool_calls"] == 1
    assert [s["kind"] for s in trace["steps"]] == ["tool_step", "tool_step"]
    assert trace["steps"][0]["tools"][0]["name"] == "create_review_ticket"
    assert "cost_usd" not in trace["steps"][1]  # the cut-off call reported no usage
    assert await spent_in_redis(app) == (pytest.approx(0.002), pytest.approx(0.002))
    # S4-16: the key can read it, and the spans show the cut-off call as cancelled
    assert trace["caller"] == "demo"
    calls = [s for s in trace["spans"] if s["name"] == "model.call"]
    assert [c["status"] for c in calls] == ["ok", "cancelled"]


def test_the_guard_counts_a_stopped_trace_after_a_restart(tmp_path):
    """The stopped trace is a log the stage 4 guard reads at startup (agent.record_spent)."""
    traces = tmp_path / "service" / "traces"
    traces.mkdir(parents=True)
    record = {"kind": "agent_trace_stopped", "totals": {"cost_usd": 0.0042}}
    (traces / "abc.json").write_text(json.dumps(record), encoding="utf-8")
    assert spent_in(logs_under(tmp_path / "service")) == pytest.approx(0.0042)


def test_the_stream_route_is_in_the_openapi_schema(tmp_path):
    app = build(tmp_path, ScriptedClient([]))
    app.dependency_overrides.pop(get_mcp_connect)
    spec = TestClient(app).get("/openapi.json").json()
    content = spec["paths"][STREAM]["post"]["responses"]["200"]["content"]
    assert "text/event-stream" in content

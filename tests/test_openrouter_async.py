"""AsyncOpenRouterClient (S4-03): streamed answers and tool calls, Retry-After, 5xx retries.

Every test plays canned HTTP replies through `httpx.MockTransport`, so no network is used.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

from factory_docs.models import ModelCallError, retry_wait
from factory_docs.openrouter import AsyncOpenRouterClient, StreamAccumulator, parse_retry_after
from tests.test_openrouter import (
    MESSAGES,
    MODEL,
    REPLY,
    SCHEMA,
    SETTINGS,
    TOOLS,
    ok,
    raw_call,
    tool_reply,
)
from tests.test_openrouter import make_client as make_sync_client

pytestmark = pytest.mark.anyio


def make_client(*steps, sampling=None):
    """Async client whose transport plays `steps` in order: an exception or a response."""
    requests, waits = [], []
    queue = list(steps)

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        step = queue.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    client = AsyncOpenRouterClient(
        SETTINGS,
        MODEL,
        "test-key",
        sampling=sampling,
        transport=httpx.MockTransport(handler),
        sleep=sleep,
    )
    return client, requests, waits


USAGE = {
    "prompt_tokens": 10,
    "completion_tokens": 4,
    "completion_tokens_details": {"reasoning_tokens": 0},
    "cost": 0.000012,
}


def chunk(delta=None, finish_reason=None, usage=None, **extra):
    body = {"id": "gen-1", "model": "vendor/model", "provider": "Vendor", **extra}
    body["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish_reason}]
    if usage:
        body["usage"] = usage
    return body


def sse(*events, done=True):
    """A streamed 200 reply: comments and chunks as OpenRouter sends them."""
    lines = [": OPENROUTER PROCESSING", ""]
    for event in events:
        lines += [f"data: {json.dumps(event)}", ""]
    if done:
        lines += ["data: [DONE]", ""]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="\n".join(lines).encode(),
    )


def text_stream(*pieces):
    events = [chunk({"role": "assistant", "content": ""})]
    events += [chunk({"content": p}) for p in pieces]
    events += [chunk(finish_reason="stop"), {**chunk(), "choices": [], "usage": USAGE}]
    return sse(*events)


class Tokens:
    def __init__(self):
        self.seen = []

    async def __call__(self, text: str) -> None:
        self.seen.append(text)


# Streamed answer
async def test_streamed_answer_passes_tokens_and_reads_usage_from_the_final_chunk():
    client, requests, _ = make_client(text_stream("Flash ", "point: ", "62 °C."))
    tokens = Tokens()
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=tokens)
    assert tokens.seen == ["Flash ", "point: ", "62 °C."]
    r = turn.response
    assert r.content == "Flash point: 62 °C."
    assert (r.finish_reason, r.provider, r.generation_id) == ("stop", "Vendor", "gen-1")
    assert (r.prompt_tokens, r.completion_tokens, r.cost_usd) == (10, 4, 0.000012)
    assert r.ttft_s is not None and 0 <= r.ttft_s <= r.latency_s
    assert turn.tool_calls == ()
    assert turn.message == {"role": "assistant", "content": "Flash point: 62 °C."}
    assert json.loads(requests[0].content)["stream"] is True


async def test_stream_works_without_a_token_callback():
    client, _, _ = make_client(text_stream("ok"))
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert turn.response.content == "ok"


# Streamed tool calls
def tool_stream():
    """Two parallel calls; the arguments arrive in fragments, interleaved between calls."""
    first = {"index": 0, "id": "c1", "type": "function", "function": {"name": "lookup"}}
    second = {"index": 1, "id": "c2", "type": "function", "function": {"name": "lookup"}}
    return sse(
        chunk({"role": "assistant", "content": None, "tool_calls": [first]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"prod'}}]}),
        chunk({"tool_calls": [second]}),
        chunk({"tool_calls": [{"index": 1, "function": {"arguments": '{"product": "B"}'}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'uct": "A"}'}}]}),
        chunk(finish_reason="tool_calls", usage=USAGE),
    )


async def test_streamed_tool_calls_are_assembled_in_order():
    client, _, _ = make_client(tool_stream())
    tokens = Tokens()
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=tokens)
    assert [(c.id, c.name, json.loads(c.arguments)) for c in turn.tool_calls] == [
        ("c1", "lookup", {"product": "A"}),
        ("c2", "lookup", {"product": "B"}),
    ]
    assert tokens.seen == []  # tool calls are not text for the user
    assert turn.response.finish_reason == "tool_calls"
    assert turn.response.ttft_s is not None
    assert turn.response.cost_usd == 0.000012
    assert [c["id"] for c in turn.message["tool_calls"]] == ["c1", "c2"]
    assert turn.message["content"] is None


async def test_streamed_tool_turn_equals_the_non_streamed_one():
    """Same calls, same assistant message: the agent loop cannot tell them apart (S4-04)."""
    streamed_client, _, _ = make_client(tool_stream())
    streamed = await streamed_client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    whole_client, _, _ = make_client(
        tool_reply(
            raw_call("c1", "lookup", '{"product": "A"}'),
            raw_call("c2", "lookup", '{"product": "B"}'),
        )
    )
    whole = await whole_client.chat_with_tools(MESSAGES, TOOLS)
    assert streamed.tool_calls == whole.tool_calls
    assert streamed.message == whole.message
    assert whole.response.ttft_s is None


async def test_streamed_tool_call_without_a_name_fails_loudly():
    piece = {"index": 0, "id": "c1", "function": {"arguments": "{}"}}
    client, requests, _ = make_client(sse(chunk({"tool_calls": [piece]}), chunk(usage=USAGE)))
    with pytest.raises(ModelCallError, match="malformed tool call"):
        await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert len(requests) == 1


# Retry-After
async def test_429_waits_as_long_as_retry_after_asks():
    busy = httpx.Response(429, headers={"Retry-After": "5"}, text="slow down")
    client, requests, waits = make_client(busy, text_stream("ok"))
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert waits == [5.0]  # not the 2 s backoff
    assert turn.response.attempts == 2
    assert len(requests) == 2


async def test_short_retry_after_keeps_the_backoff():
    busy = httpx.Response(429, headers={"Retry-After": "1"}, text="slow down")
    client, _, waits = make_client(busy, tool_reply(raw_call("c1", "lookup", "{}")))
    await client.chat_with_tools(MESSAGES, TOOLS)
    assert waits == [2.0]


async def test_retry_after_over_the_limit_gives_up_at_once():
    busy = httpx.Response(429, headers={"Retry-After": "120"}, text="slow down")
    client, requests, waits = make_client(busy)
    with pytest.raises(ModelCallError, match="over the 20 s limit") as e:
        await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert (e.value.status, e.value.attempts) == (429, 1)
    assert waits == []
    assert len(requests) == 1


def test_retry_after_is_read_as_seconds_or_as_an_http_date():
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after("1.5") == 1.5
    assert parse_retry_after("Thu, 10 Dec 2026 12:00:30 GMT", now) == 30.0
    assert parse_retry_after("Thu, 10 Dec 2026 11:00:00 GMT", now) == 0.0  # in the past
    assert parse_retry_after(None) is None
    assert parse_retry_after("soon") is None


def test_retry_wait_rules():
    assert [retry_wait(n, 2.0) for n in (1, 2, 3)] == [2.0, 4.0, 8.0]
    assert retry_wait(1, 2.0, retry_after_s=5.0, max_retry_after_s=20.0) == 5.0
    assert retry_wait(3, 2.0, retry_after_s=5.0, max_retry_after_s=20.0) == 8.0
    assert retry_wait(1, 2.0, retry_after_s=21.0, max_retry_after_s=20.0) is None
    assert retry_wait(1, 2.0, retry_after_s=99.0) == 99.0  # no limit given (Ollama)


# 5xx and stream failures
async def test_5xx_is_retried_with_backoff():
    client, _, waits = make_client(
        httpx.Response(503, text="busy"), httpx.Response(502, text="bad gw"), text_stream("ok")
    )
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert turn.response.attempts == 3
    assert waits == [2.0, 4.0]


async def test_5xx_gives_up_after_max_retries():
    client, requests, waits = make_client(*[httpx.Response(503, text="busy")] * 4)
    with pytest.raises(ModelCallError, match="gave up after 4 attempts") as e:
        await client.chat_with_tools(MESSAGES, TOOLS)
    assert e.value.status == 503
    assert waits == [2.0, 4.0, 8.0]
    assert len(requests) == 4


async def test_client_error_is_not_retried():
    client, requests, waits = make_client(httpx.Response(401, text="no key"))
    with pytest.raises(ModelCallError, match="HTTP 401"):
        await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert (len(requests), waits) == (1, [])


async def test_timeout_before_the_stream_is_retried():
    client, _, waits = make_client(httpx.ReadTimeout("slow"), text_stream("ok"))
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert (turn.response.attempts, waits) == (2, [2.0])


MID_STREAM_ERROR = {
    **chunk(finish_reason="error"),
    "error": {"code": "server_error", "message": "provider disconnected"},
}


async def test_error_before_any_token_is_retried():
    client, _, waits = make_client(sse(MID_STREAM_ERROR), text_stream("ok"))
    tokens = Tokens()
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=tokens)
    assert turn.response.content == "ok"
    assert tokens.seen == ["ok"]
    assert waits == [2.0]


async def test_error_after_a_token_is_final():
    """The caller has already shown 'Flash ': a retry would show the answer twice."""
    client, requests, waits = make_client(sse(chunk({"content": "Flash "}), MID_STREAM_ERROR))
    tokens = Tokens()
    with pytest.raises(ModelCallError, match="after tokens were sent"):
        await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=tokens)
    assert tokens.seen == ["Flash "]
    assert (len(requests), waits) == (1, [])


async def test_stream_cut_before_done_is_a_failure():
    def call(arguments):
        return chunk({"tool_calls": [raw_call("c1", "lookup", arguments) | {"index": 0}]})

    cut = sse(call('{"pro'), done=False)
    whole = sse(call('{"product": "A"}'), chunk(finish_reason="tool_calls", usage=USAGE))
    client, _, waits = make_client(cut, whole)
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert turn.tool_calls[0].arguments == '{"product": "A"}'  # the cut call was not used
    assert waits == [2.0]


def test_accumulator_without_chunks_is_an_error():
    from factory_docs.models import AttemptFailed

    with pytest.raises(AttemptFailed, match="empty stream"):
        StreamAccumulator().reply()


# Request bodies
STREAM_BODY = (
    b'{"model":"vendor/model","messages":[{"role":"system","content":"s"},'
    b'{"role":"user","content":"u"}],"tools":[{"type":"function","function":{"name":"lookup",'
    b'"description":"Look up a product.","parameters":{"type":"object","properties":'
    b'{"product":{"type":"string"}},"required":["product"]}}}],"tool_choice":"auto",'
    b'"provider":{"require_parameters":true},"max_tokens":100,"reasoning":{"effort":"none"},'
    b'"stream":true}'
)


async def test_stream_request_bytes():
    client, requests, _ = make_client(text_stream("ok"))
    await client.chat_with_tools(MESSAGES, TOOLS, stream=True)
    assert requests[0].content == STREAM_BODY
    assert requests[0].headers["Authorization"] == "Bearer test-key"
    assert requests[0].url == "https://openrouter.test/api/v1/chat/completions"


@pytest.mark.parametrize("sampling", [None, {"temperature": 0.0}])
async def test_async_tool_request_bytes_equal_the_sync_ones(sampling):
    sync_client, sync_requests, _ = make_sync_client(
        tool_reply(raw_call("c1", "lookup", "{}")), sampling=sampling
    )
    sync_client.chat_with_tools(MESSAGES, TOOLS, tool_choice="required")
    client, requests, _ = make_client(tool_reply(raw_call("c1", "lookup", "{}")), sampling=sampling)
    turn = await client.chat_with_tools(MESSAGES, TOOLS, tool_choice="required")
    assert requests[0].content == sync_requests[0].content
    assert turn.response.content is None and turn.response.cost_usd == REPLY["usage"]["cost"]


@pytest.mark.parametrize("schema_name", [None, "memory_summary"])
@pytest.mark.parametrize("sampling", [None, {"temperature": 0.0}])
async def test_async_complete_bytes_and_reply_equal_the_sync_ones(sampling, schema_name):
    """S4-04: the agent's summary call on the async client sends what the sync client sent."""
    name = {} if schema_name is None else {"schema_name": schema_name}
    sync_client, sync_requests, _ = make_sync_client(ok(), sampling=sampling)
    expected = sync_client.complete(MESSAGES, SCHEMA, **name)
    client, requests, _ = make_client(ok(), sampling=sampling)
    response = await client.complete(MESSAGES, SCHEMA, **name)
    assert requests[0].content == sync_requests[0].content
    untimed = {"latency_s": 0.0, "total_s": 0.0}
    assert replace(response, **untimed) == replace(expected, **untimed)


async def test_async_complete_retries_a_5xx_like_the_sync_client():
    client, requests, waits = make_client(httpx.Response(503), ok())
    response = await client.complete(MESSAGES, SCHEMA)
    assert len(requests) == 2 and waits == [SETTINGS.backoff_s]
    assert response.attempts == 2 and response.content == "{}"


async def test_client_closes_in_async_with():
    client, _, _ = make_client()
    async with client:
        pass
    assert client.http.is_closed

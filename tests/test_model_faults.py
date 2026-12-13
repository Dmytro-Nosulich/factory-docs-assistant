"""Model faults (S4-15): `MODEL_FAULTS` parsing, the fault transport under the real async client,
and which model errors are `transient` (may fall back).

No network: the transport under the faults is `httpx.MockTransport` with canned replies.
"""

import json
import ssl

import httpx
import pytest

from factory_docs.model_faults import (
    FALLBACK_ENV,
    PRIMARY_ENV,
    FaultTransport,
    ModelFault,
    fault_transport_from_env,
    parse_model_faults,
)
from factory_docs.models import AttemptFailed, ModelCallError, acall_with_retry
from factory_docs.openrouter import AsyncOpenRouterClient
from tests.test_openrouter import MESSAGES, MODEL, REPLY, SCHEMA, SETTINGS, TOOLS, make_client, ok
from tests.test_openrouter_async import chunk, sse, text_stream

pytestmark = pytest.mark.anyio


def faulty_client(text: str, reply=None):
    """The real async client over FaultTransport(faults) over a MockTransport that answers every
    request it gets with `reply` (default: a plain JSON reply) and counts them."""
    reached: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        reached.append(request)
        return reply() if reply else httpx.Response(200, json=REPLY)

    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    transport = FaultTransport(parse_model_faults(text), httpx.MockTransport(handler))
    client = AsyncOpenRouterClient(SETTINGS, MODEL, "test-key", transport=transport, sleep=sleep)
    return client, transport, reached, waits


# parsing


def test_faults_parse_with_and_without_a_count():
    assert parse_model_faults("503, 429:2,timeout") == [
        ModelFault("503"),
        ModelFault("429", 2),
        ModelFault("timeout"),
    ]
    assert parse_model_faults("") == [] and parse_model_faults(None) == []
    assert [f.describe() for f in parse_model_faults("503:1,timeout")] == ["503:1", "timeout"]


@pytest.mark.parametrize("text", ["500", "schema", "503:0", "503:x", "lost", "ssl"])
def test_unknown_faults_and_bad_counts_are_refused(text):
    with pytest.raises(ValueError):
        parse_model_faults(text)


def test_the_environment_names_the_faults_of_each_client(monkeypatch):
    monkeypatch.delenv(PRIMARY_ENV, raising=False)
    assert fault_transport_from_env(PRIMARY_ENV) is None
    monkeypatch.setenv(FALLBACK_ENV, "429:1")
    assert fault_transport_from_env(FALLBACK_ENV).describe() == ["429:1"]
    monkeypatch.setenv(PRIMARY_ENV, "502")
    with pytest.raises(ValueError):  # a typo stops the process from starting
        fault_transport_from_env(PRIMARY_ENV)


# the transport under the real client


@pytest.mark.parametrize(
    ("fault", "status"), [("503", 503), ("429", 429), ("timeout", None), ("tls", None)]
)
async def test_every_attempt_fails_and_the_error_is_transient(fault, status):
    client, transport, reached, waits = faulty_client(fault)
    with pytest.raises(ModelCallError) as e:
        await client.chat_with_tools(MESSAGES, TOOLS)
    await client.aclose()
    assert e.value.status == status and e.value.transient is True
    assert e.value.attempts == SETTINGS.max_retries + 1 and "injected model fault" in str(e.value)
    assert waits == [2.0, 4.0, 8.0]  # the client's real backoff ran
    assert reached == [] and transport.injected == SETTINGS.max_retries + 1


async def test_a_count_fails_only_the_first_attempts_of_each_call():
    client, transport, reached, waits = faulty_client("503:1")
    first = await client.complete(MESSAGES, SCHEMA)
    assert first.attempts == 2 and len(reached) == 1 and waits == [2.0]
    other = [*MESSAGES, {"role": "user", "content": "another call"}]
    second = await client.complete(other, SCHEMA)  # another body: counted afresh
    await client.aclose()
    assert second.attempts == 2 and len(reached) == 2 and transport.injected == 2


@pytest.mark.parametrize("fault", ["503:1", "tls:1"])
async def test_a_streamed_call_meets_the_fault_and_recovers_on_the_retry(fault):
    client, _, reached, _ = faulty_client(fault, reply=lambda: text_stream("Hi", "!"))
    pieces = []

    async def on_token(text):
        pieces.append(text)

    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=on_token)
    await client.aclose()
    assert turn.response.attempts == 2 and turn.response.content == "Hi!" and len(reached) == 1
    assert "".join(pieces) == "Hi!"


async def test_other_requests_pass_through_untouched():
    reached = []

    async def handler(request):
        reached.append(request.url.path)
        return httpx.Response(200, json={"data": []})

    transport = FaultTransport(parse_model_faults("503"), httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport, base_url="https://x.test/api/v1") as http:
        assert (await http.get("/models")).status_code == 200
    assert reached == ["/api/v1/models"] and transport.injected == 0


# which errors are transient


async def run_attempts(*failures: AttemptFailed, max_retries: int = 2):
    queue = list(failures)

    async def attempt():
        if queue:
            raise queue.pop(0)
        return "ok"

    async def sleep(_):
        return None

    return await acall_with_retry(attempt, max_retries, 1.0, sleep, max_retry_after_s=20)


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, None])
async def test_retries_used_up_on_a_service_failure_are_transient(status):
    failure = AttemptFailed(f"HTTP {status}", status, retryable=True)
    with pytest.raises(ModelCallError) as e:
        await run_attempts(failure, failure, failure)
    assert e.value.transient is True and e.value.status == status


async def test_a_retry_after_over_the_limit_is_transient():
    with pytest.raises(ModelCallError) as e:
        await run_attempts(AttemptFailed("HTTP 429", 429, True, retry_after_s=120))
    assert e.value.transient is True and e.value.attempts == 1


@pytest.mark.parametrize("status", [400, 401, 402, 404, None])
async def test_a_failure_that_cannot_be_retried_is_not_transient(status):
    """400 (the request), 402 (credit, the same key on any model), a malformed reply (None)."""
    with pytest.raises(ModelCallError) as e:
        await run_attempts(AttemptFailed(f"HTTP {status}", status, retryable=False))
    assert e.value.transient is False


async def test_a_stream_cut_after_tokens_were_sent_is_not_transient():
    def cut():  # a token, then the connection drops before [DONE]
        return sse(
            chunk({"role": "assistant", "content": ""}), chunk({"content": "Hello"}), done=False
        )

    client, _, _, _ = faulty_client("", reply=cut)
    pieces = []

    async def on_token(text):
        pieces.append(text)

    with pytest.raises(ModelCallError) as e:
        await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=on_token)
    await client.aclose()
    assert pieces == ["Hello"] and e.value.transient is False


# raw TLS and socket errors (S4-26): httpx does not wrap them


class BrokenAfter(httpx.AsyncByteStream):
    """A 200 stream body that sends `lines`, then fails as a broken TLS record does."""

    def __init__(self, lines: list[str]):
        self.lines = lines

    async def __aiter__(self):
        for line in self.lines:
            yield (line + "\n").encode()
        raise ssl.SSLError(1, "[SSL: SSLV3_ALERT_BAD_RECORD_MAC] bad record mac")


def broken_stream(*events) -> httpx.Response:
    lines = [f"data: {json.dumps(event)}\n" for event in events]
    return httpx.Response(200, stream=BrokenAfter(lines), headers=sse().headers)


async def test_the_injected_tls_error_is_raw_ssl_as_in_the_benchmark():
    """The fault reproduces T16: an unwrapped ssl.SSLError out of httpx, not a TransportError."""
    transport = FaultTransport(parse_model_faults("tls"), httpx.MockTransport(lambda r: None))
    async with httpx.AsyncClient(transport=transport, base_url="https://x.test/api/v1") as http:
        with pytest.raises(ssl.SSLError) as e:
            await http.post("/chat/completions", json={})
    assert isinstance(e.value, OSError) and not isinstance(e.value, httpx.TransportError)


async def test_a_tls_error_before_any_token_is_retried():
    replies = [broken_stream(chunk({"role": "assistant", "content": ""})), text_stream("Hi")]
    client, _, reached, waits = faulty_client("", reply=lambda: replies.pop(0))
    turn = await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=None)
    await client.aclose()
    assert turn.response.attempts == 2 and turn.response.content == "Hi" and waits == [2.0]


async def test_a_tls_error_after_tokens_were_sent_is_final_and_not_transient():
    client, _, reached, _ = faulty_client(
        "",
        reply=lambda: broken_stream(
            chunk({"role": "assistant", "content": ""}), chunk({"content": "Hello"})
        ),
    )
    pieces = []

    async def on_token(text):
        pieces.append(text)

    with pytest.raises(ModelCallError) as e:
        await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=on_token)
    await client.aclose()
    assert pieces == ["Hello"] and len(reached) == 1
    assert e.value.transient is False and "network error" in str(e.value)


async def test_an_os_error_of_the_token_callback_is_not_taken_for_the_network():
    client, _, reached, waits = faulty_client("", reply=lambda: text_stream("Hi", "!"))

    async def on_token(text):
        raise BrokenPipeError("the caller's own pipe")

    with pytest.raises(BrokenPipeError, match="the caller's own pipe"):
        await client.chat_with_tools(MESSAGES, TOOLS, stream=True, on_token=on_token)
    await client.aclose()
    assert len(reached) == 1 and waits == []  # not retried


@pytest.mark.parametrize("error", [ssl.SSLError(1, "bad record mac"), ConnectionResetError(54)])
def test_the_sync_client_retries_a_raw_tls_or_socket_error(error):
    client, requests, waits = make_client(error, ok())
    response = client.complete(MESSAGES, SCHEMA)
    assert response.attempts == 2 and len(requests) == 2 and waits == [2.0]


def test_the_sync_client_gives_up_on_raw_tls_errors_as_a_transient_failure():
    error = ssl.SSLError(1, "bad record mac")
    client, _, _ = make_client(*[error] * (SETTINGS.max_retries + 1))
    with pytest.raises(ModelCallError) as e:
        client.complete(MESSAGES, SCHEMA)
    assert e.value.transient is True and e.value.status is None

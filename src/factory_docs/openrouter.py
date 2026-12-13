"""OpenRouter chat client with structured output, timeout and retry, S1-07.

HTTP only: it sends chat messages with a JSON schema and returns the raw reply with usage,
cost and timing. Parsing and validating the reply is `extract.py`'s job. Since S3-02 it can
also send OpenAI-format tools and return the model's tool calls (`chat_with_tools`); the
structured-output request bodies of stages 1 and 2 are unchanged. No response-healing
plugin is used, so the share of valid first responses stays an honest measurement.

Since S4-03 there is also `AsyncOpenRouterClient` for the service (decision 32): the same
request bodies on `httpx.AsyncClient`, with an optional streamed reply (server-sent events)
that passes each text piece to a callback and records the time to the first token. Both
clients wait as long as a `Retry-After` header asks, up to `retry_after_max_s`. Since S4-04 the
async client also has `complete`, for the agent's session summary call (S3-11); its body is
built by the same `request_body`, so it is byte-identical to the sync client's.

S4-17: `on_attempt_error(status)` is told about every failed attempt of the async client, the
retried ones too (status: the HTTP status, or None for a timeout or a network error), so the
service can count a provider 429 or 503 that a retry hid. The default (None) changes nothing.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from factory_docs.config import OpenRouterModel, OpenRouterSettings
from factory_docs.models import (
    AttemptFailed,
    ModelCallError,
    ModelResponse,
    TokenCallback,
    ToolCall,
    ToolTurn,
    acall_with_retry,
    call_with_retry,
)

RETRY_STATUS = {408, 429, 500, 502, 503, 504}
SCHEMA_NAME = "safety_data_sheet"  # stage 1 default, so stage 1 request bodies stay the same


class _OpenRouterBase:
    """The request bodies, shared by the sync and the async client (S4-03)."""

    def __init__(
        self,
        settings: OpenRouterSettings,
        model: OpenRouterModel,
        sampling: dict[str, float] | None = None,
    ):
        """sampling: the values to send (`config.sent_sampling`); None sends none (I-003)."""
        self.settings = settings
        self.model = model
        self.sampling = sampling

    def request_body(
        self, messages: list[dict[str, str]], schema: dict, schema_name: str = SCHEMA_NAME
    ) -> dict:
        body = {
            "model": self.model.slug,
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
            # Route only to upstream providers that support every parameter we send.
            "provider": {"require_parameters": True},
            "max_tokens": self.model.max_tokens,
        }
        return self._add_options(body)

    def tool_request_body(
        self, messages: list[dict], tools: list[dict], tool_choice: str | dict = "auto"
    ) -> dict:
        """A chat request with OpenAI-format tools and no response_format (S3-02).

        require_parameters makes OpenRouter route only to providers that support tools.
        """
        body = {
            "model": self.model.slug,
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "provider": {"require_parameters": True},
            "max_tokens": self.model.max_tokens,
        }
        return self._add_options(body)

    def stream_tool_request_body(
        self, messages: list[dict], tools: list[dict], tool_choice: str | dict = "auto"
    ) -> dict:
        """The tool request with `stream` appended last (S4-03). OpenRouter sends the usage
        and cost in the final chunk of a stream, so nothing else is asked for."""
        return self.tool_request_body(messages, tools, tool_choice) | {"stream": True}

    def _add_options(self, body: dict) -> dict:
        """Reasoning effort and sampling, appended last (the order is part of the bytes)."""
        if self.model.reasoning_effort:
            body["reasoning"] = {"effort": self.model.reasoning_effort}
        if self.sampling:
            body.update(self.sampling)
        return body


class OpenRouterClient(_OpenRouterBase):
    def __init__(
        self,
        settings: OpenRouterSettings,
        model: OpenRouterModel,
        api_key: str,
        sampling: dict[str, float] | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """sampling: the values to send (`config.sent_sampling`); None sends none (I-003)."""
        super().__init__(settings, model, sampling)
        self.sleep = sleep
        self.http = httpx.Client(
            base_url=settings.base_url,
            timeout=settings.timeout_s,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    def close(self) -> None:
        self.http.close()

    def complete(
        self, messages: list[dict[str, str]], schema: dict, schema_name: str = SCHEMA_NAME
    ) -> ModelResponse:
        """One chat completion; retries timeouts, network errors, 408/429/5xx with backoff.

        schema_name is the name OpenRouter passes on with the schema: the stage 1 default, or
        e.g. `rag_answer` for the answer pipeline (S2-13).
        """
        body = self.request_body(messages, schema, schema_name)
        data, latency_s, total_s, attempts = self._retry(lambda: self._post(body))
        return parse_response(data, latency_s, total_s, attempts)

    def chat_with_tools(
        self, messages: list[dict], tools: list[dict], tool_choice: str | dict = "auto"
    ) -> ToolTurn:
        """One chat completion that may ask for tools; retried like `complete`.

        Retrying is safe here: a model call has no side effects (the tools run elsewhere).
        """
        body = self.tool_request_body(messages, tools, tool_choice)
        data, latency_s, total_s, attempts = self._retry(lambda: self._post(body))
        return parse_tool_turn(data, latency_s, total_s, attempts)

    def _retry(self, attempt: Callable[[], dict]) -> tuple[dict, float, float, int]:
        s = self.settings
        return call_with_retry(attempt, s.max_retries, s.backoff_s, self.sleep, s.retry_after_max_s)

    def _post(self, body: dict) -> dict:
        try:
            r = self.http.post("/chat/completions", json=body)
        except httpx.TimeoutException as e:
            raise AttemptFailed(f"timeout: {e!r}") from e
        except httpx.TransportError as e:
            raise AttemptFailed(f"network error: {e!r}") from e
        except OSError as e:  # unwrapped by httpx, e.g. ssl.SSLError (S4-26): see _stream
            raise AttemptFailed(f"network error: {e!r}") from e
        check_status(r)
        return check_data(r.json())


class AsyncOpenRouterClient(_OpenRouterBase):
    """The tool-calling client for the service and the async agent loop (S4-03, decision 32).

    Create it once (the FastAPI lifespan, S4-05) and close it with `aclose`, or use it in
    `async with`. `chat_with_tools` for the agent loop, and `complete` (S4-04, user's choice) for
    the agent's session summary call; the stage 1 and 2 `complete` paths keep the sync client.
    """

    def __init__(
        self,
        settings: OpenRouterSettings,
        model: OpenRouterModel,
        api_key: str,
        sampling: dict[str, float] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_attempt_error: Callable[[int | None], None] | None = None,
    ):
        super().__init__(settings, model, sampling)
        self.sleep = sleep
        self.on_attempt_error = on_attempt_error
        self.http = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_s,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    async def __aenter__(self) -> "AsyncOpenRouterClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def complete(
        self, messages: list[dict[str, str]], schema: dict, schema_name: str = SCHEMA_NAME
    ) -> ModelResponse:
        """One structured-output completion, as the sync client's `complete` (S4-04)."""
        body = self.request_body(messages, schema, schema_name)
        data, latency_s, total_s, attempts = await self._retry(lambda: self._post(body))
        return parse_response(data, latency_s, total_s, attempts)

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        tool_choice: str | dict = "auto",
        *,
        stream: bool = False,
        on_token: TokenCallback | None = None,
    ) -> ToolTurn:
        """One chat completion that may ask for tools, retried like the sync client.

        stream=True reads the reply as server-sent events, awaits on_token(text) for every
        content piece and sets `ttft_s`. A failure before any piece went to on_token is retried
        as usual; after one it is final, since the caller has already shown those tokens.
        """
        if stream:
            body = self.stream_tool_request_body(messages, tools, tool_choice)
            result, latency_s, total_s, attempts = await self._retry(
                lambda: self._stream(body, on_token)
            )
            data, ttft_s = result
        else:
            body = self.tool_request_body(messages, tools, tool_choice)
            data, latency_s, total_s, attempts = await self._retry(lambda: self._post(body))
            ttft_s = None
        return parse_tool_turn(data, latency_s, total_s, attempts, ttft_s)

    async def _retry(self, attempt):
        s = self.settings
        return await acall_with_retry(
            self._reported(attempt), s.max_retries, s.backoff_s, self.sleep, s.retry_after_max_s
        )

    def _reported(self, attempt):
        """The attempt, telling `on_attempt_error` about each failure before it is retried."""
        hook = self.on_attempt_error
        if hook is None:
            return attempt

        async def reported():
            try:
                return await attempt()
            except AttemptFailed as e:
                hook(e.status)
                raise

        return reported

    async def _post(self, body: dict) -> dict:
        try:
            r = await self.http.post("/chat/completions", json=body)
        except httpx.TimeoutException as e:
            raise AttemptFailed(f"timeout: {e!r}") from e
        except httpx.TransportError as e:
            raise AttemptFailed(f"network error: {e!r}") from e
        except OSError as e:  # unwrapped by httpx, e.g. ssl.SSLError (S4-26): see _stream
            raise AttemptFailed(f"network error: {e!r}") from e
        check_status(r)
        return check_data(r.json())

    async def _stream(
        self, body: dict, on_token: TokenCallback | None
    ) -> tuple[dict, float | None]:
        """One streamed attempt: (the reply as a non-streamed reply would look, ttft_s)."""
        start = time.perf_counter()
        ttft_s = None
        sent = False  # a piece already went to on_token: from then on nothing is retried
        in_callback = False  # an error of on_token itself is the caller's, not the network's
        acc = StreamAccumulator()
        try:
            async with self.http.stream("POST", "/chat/completions", json=body) as r:
                if r.status_code != 200:
                    await r.aread()
                    check_status(r)
                done = False
                async for payload in iter_sse_data(r.aiter_lines()):
                    if payload == "[DONE]":
                        done = True
                        break
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError as e:
                        raise AttemptFailed(f"bad stream chunk: {payload[:200]!r}") from e
                    text, has_delta = acc.add(chunk)
                    if has_delta and ttft_s is None:
                        ttft_s = time.perf_counter() - start
                    if text and on_token is not None:
                        sent = True
                        in_callback = True
                        await on_token(text)
                        in_callback = False
                if not done:  # the connection closed early: the reply may be cut short
                    raise AttemptFailed("stream ended before [DONE]")
        except httpx.TimeoutException as e:
            raise _final_if_sent(AttemptFailed(f"timeout: {e!r}"), sent) from e
        except httpx.TransportError as e:
            raise _final_if_sent(AttemptFailed(f"network error: {e!r}"), sent) from e
        except OSError as e:
            # httpx wraps only what its own transport raises. A broken TLS record (ssl.SSLError,
            # an OSError) or a reset socket can come through raw from the TLS layer below it, and
            # was then neither retried nor sent to the fallback (S4-26, T16 of the S4-20 bench).
            if in_callback:
                raise
            raise _final_if_sent(AttemptFailed(f"network error: {e!r}"), sent) from e
        except AttemptFailed as e:
            if not sent:
                raise
            raise _final_if_sent(e, sent) from e
        return check_data(acc.reply()), (round(ttft_s, 3) if ttft_s is not None else None)


def _final_if_sent(e: AttemptFailed, sent: bool) -> AttemptFailed:
    if not sent:
        return e
    return AttemptFailed(f"{e} (after tokens were sent; not retried)", e.status, retryable=False)


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds from a Retry-After header: a number of seconds or an HTTP date (S4-03)."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


def check_status(r: httpx.Response) -> None:
    """A non-200 reply is a failed attempt; 408/429/5xx can be retried. The body must be read."""
    if r.status_code == 200:
        return
    retryable = r.status_code in RETRY_STATUS
    raise AttemptFailed(
        f"HTTP {r.status_code}: {r.text[:500]}",
        r.status_code,
        retryable,
        parse_retry_after(r.headers.get("retry-after")),
    )


def listed_models(settings: OpenRouterSettings, get: Callable = httpx.get) -> dict[str, dict]:
    """Every model on OpenRouter's public `GET /models` (no key, no cost), by slug: its
    supported parameters, context length and price (S3-02 `make model-info`; S4-20 records the
    prices a benchmark was costed with)."""
    response = get(f"{settings.base_url}/models", timeout=settings.timeout_s)
    response.raise_for_status()
    return {m["id"]: m for m in response.json()["data"]}


def per_mtok(per_token: str | None) -> float | None:
    """OpenRouter gives USD per token as a string; config.toml keeps USD per 1M tokens."""
    return None if per_token is None else round(float(per_token) * 1_000_000, 6)


def listed_price(entry: dict) -> tuple[float | None, float | None]:
    """USD per 1M prompt and completion tokens of a `listed_models` entry."""
    pricing = entry.get("pricing") or {}
    return per_mtok(pricing.get("prompt")), per_mtok(pricing.get("completion"))


def check_data(data: dict) -> dict:
    """OpenRouter can also report an error inside a 200 response, at the top or per choice."""
    choices = data.get("choices") or [{}]
    error = data.get("error") or choices[0].get("error")
    if error:
        code = error.get("code")
        retryable = code in RETRY_STATUS
        raise AttemptFailed(f"API error {code}: {error.get('message')}", code, retryable)
    if not data.get("choices"):
        raise AttemptFailed(f"no choices in response: {str(data)[:500]}", retryable=False)
    return data


async def iter_sse_data(lines: AsyncIterator[str]) -> AsyncIterator[str]:
    """The `data:` payloads of a server-sent event stream, `[DONE]` included (S4-03).

    Blank lines and comments (OpenRouter sends `: OPENROUTER PROCESSING` while it waits for
    the provider) are skipped. The caller stops at `[DONE]`; a stream without it was cut.
    """
    async for line in lines:
        if not line.startswith("data:"):
            continue
        payload = line[len("data:") :].strip()
        if payload:
            yield payload


class StreamAccumulator:
    """Builds one reply from the chunks of a streamed chat completion (S4-03).

    Text pieces are joined. Tool calls arrive in pieces keyed by `index`: the first carries
    the id and the function name, later ones append to the arguments. The usage with the cost
    comes in the final chunk. `reply()` returns the shape of a non-streamed reply, so
    `parse_tool_turn` checks and parses both the same way.
    """

    def __init__(self) -> None:
        self.text: list[str] = []
        self.calls: dict[int, dict] = {}
        self.finish_reason: str | None = None
        self.meta: dict = {}
        self.usage: dict | None = None
        self.chunks = 0

    def add(self, chunk: dict) -> tuple[str | None, bool]:
        """Take one chunk; return (its text piece, whether it carried any delta)."""
        self.chunks += 1
        choices = chunk.get("choices") or []
        error = chunk.get("error") or (choices[0].get("error") if choices else None)
        if error:
            code = error.get("code")
            message = f"API error in stream {code}: {error.get('message')}"
            # A text code (e.g. "server_error") is a provider failure, so it may be retried
            retryable = not isinstance(code, int) or code in RETRY_STATUS
            raise AttemptFailed(message, code if isinstance(code, int) else None, retryable)
        for key in ("id", "model", "provider"):
            if chunk.get(key) and key not in self.meta:
                self.meta[key] = chunk[key]
        if chunk.get("usage"):
            self.usage = chunk["usage"]
        if not choices:
            return None, False
        choice = choices[0]
        if choice.get("finish_reason") == "error":
            raise AttemptFailed("stream ended with finish_reason error")
        if choice.get("finish_reason"):
            self.finish_reason = choice["finish_reason"]
        delta = choice.get("delta") or {}
        text = delta.get("content") or None
        if text:
            self.text.append(text)
        pieces = delta.get("tool_calls") or []
        for piece in pieces:
            self._add_call_piece(piece)
        return text, bool(text or pieces)

    def _add_call_piece(self, piece: dict) -> None:
        index = piece.get("index")
        if index is None:  # not sent by every provider: a new id starts a new call
            index = len(self.calls) if piece.get("id") or not self.calls else max(self.calls)
        slot = self.calls.setdefault(
            index, {"id": None, "type": "function", "function": {"name": None, "arguments": None}}
        )
        if piece.get("id"):
            slot["id"] = piece["id"]
        function = piece.get("function") or {}
        if function.get("name"):
            slot["function"]["name"] = function["name"]
        if function.get("arguments") is not None:
            slot["function"]["arguments"] = (slot["function"]["arguments"] or "") + function[
                "arguments"
            ]

    def reply(self) -> dict:
        if not self.chunks:
            raise AttemptFailed("empty stream: no chunks before [DONE]")
        message: dict = {"role": "assistant", "content": "".join(self.text) or None}
        if self.calls:
            message["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]
        choice = {"finish_reason": self.finish_reason, "message": message}
        return {**self.meta, "choices": [choice], "usage": self.usage}


def parse_response(
    data: dict, latency_s: float, total_s: float, attempts: int, ttft_s: float | None = None
) -> ModelResponse:
    choice = data["choices"][0]
    usage = data.get("usage") or {}
    return ModelResponse(
        content=(choice.get("message") or {}).get("content"),
        finish_reason=choice.get("finish_reason"),
        response_model=data.get("model"),
        provider=data.get("provider"),
        generation_id=data.get("id"),
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        reasoning_tokens=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        cost_usd=usage.get("cost"),
        latency_s=round(latency_s, 3),
        total_s=round(total_s, 3),
        attempts=attempts,
        ttft_s=ttft_s,
    )


def parse_tool_turn(
    data: dict, latency_s: float, total_s: float, attempts: int, ttft_s: float | None = None
) -> ToolTurn:
    """The reply plus its tool calls and the assistant message for the history (S3-02).

    A tool call without an id, a function name or arguments is a format change, so it fails
    loudly (ModelCallError) instead of becoming a silent None.
    """
    response = parse_response(data, latency_s, total_s, attempts, ttft_s)
    raw_calls = (data["choices"][0].get("message") or {}).get("tool_calls") or []
    calls = []
    for raw in raw_calls:
        function = raw.get("function") or {}
        call_id, name, arguments = raw.get("id"), function.get("name"), function.get("arguments")
        if not call_id or not name or arguments is None:
            raise ModelCallError(f"malformed tool call: {str(raw)[:500]}", None, attempts)
        calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
    message: dict = {"role": "assistant", "content": response.content}
    if calls:
        message["tool_calls"] = [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
            for c in calls
        ]
    return ToolTurn(response=response, tool_calls=tuple(calls), message=message)

"""Shared model interface: what every client returns and how calls are retried, S1-09.

A client turns chat messages plus a JSON schema into a `ModelResponse` (the raw reply with
tokens, cost and timing). Prompt rendering and validation live in `extract.py`, so a new
model needs only a new client, never changes in the runner.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypeVar

T = TypeVar("T")


class ModelCallError(Exception):
    """The call failed for good: a non-retryable error, or retries used up.

    transient (S4-15, decision 40): the failure was the service's at that moment (a timeout, a
    network error, 408, 429 or 5xx that outlasted the retries, or a Retry-After over the limit),
    so another model may answer. False for a failure the request itself causes (400), a failure
    the same key would meet on any model (402 credit), a malformed reply, or a stream cut after
    tokens were sent."""

    def __init__(self, message: str, status: int | None, attempts: int, transient: bool = False):
        super().__init__(message)
        self.status = status
        self.attempts = attempts
        self.transient = transient


@dataclass(frozen=True)
class ModelResponse:
    content: str | None
    finish_reason: str | None
    response_model: str | None
    provider: str | None
    generation_id: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    reasoning_tokens: int | None
    cost_usd: float | None
    latency_s: float  # the successful attempt
    total_s: float  # all attempts, including backoff waits
    attempts: int
    details: dict | None = None  # client-specific extras, e.g. Ollama's timing breakdown
    model_digest: str | None = None  # exact local build behind the tag (Ollama), S1-16
    # Streamed calls only (S4-03): seconds from the start of the successful attempt to its first
    # content or tool-call delta. None when the reply came in one piece.
    ttft_s: float | None = None


class ChatClient(Protocol):
    """schema_name: what the structured-output schema is called, where the API takes a name
    (OpenRouter); the client's default when not given (S2-13)."""

    def complete(
        self, messages: list[dict[str, str]], schema: dict, schema_name: str = ...
    ) -> ModelResponse: ...


@dataclass(frozen=True)
class ToolCall:
    """One tool call the model asked for (OpenAI format), S3-02.

    arguments is the raw JSON text the model wrote: parsing and validating it is the tool
    registry's job (S3-03), so a bad argument can go back to the model as text.
    """

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ToolTurn:
    """One model call with tools, S3-02.

    response: content, finish reason, tokens, cost and timing, as for any call.
    tool_calls: what the model asked to run; empty when it answered in text.
    message: the assistant message to append to the history unchanged before the tool results.
    """

    response: ModelResponse
    tool_calls: tuple[ToolCall, ...]
    message: dict


TokenCallback = Callable[[str], Awaitable[None]]


class AsyncChatClient(Protocol):
    """The async `ChatClient` (S4-04): the agent's session summary call."""

    async def complete(
        self, messages: list[dict[str, str]], schema: dict, schema_name: str = ...
    ) -> ModelResponse: ...


class AsyncToolChatClient(Protocol):
    """A client the agent loop can use (S3-04; async since S4-04): chat messages plus
    OpenAI-format tools. stream=True passes each text piece of the reply to on_token as it
    arrives (S4-03)."""

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        tool_choice: str | dict = ...,
        *,
        stream: bool = ...,
        on_token: TokenCallback | None = ...,
    ) -> ToolTurn: ...


class AttemptFailed(Exception):
    """One attempt failed; `retryable` says whether trying again can help.

    retry_after_s: how long the server asked us to wait (a `Retry-After` header), S4-03.
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        retryable: bool = True,
        retry_after_s: float | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.retry_after_s = retry_after_s


def retry_wait(
    attempts: int,
    backoff_s: float,
    retry_after_s: float | None = None,
    max_retry_after_s: float | None = None,
) -> float | None:
    """Seconds to wait after failed attempt number `attempts`, or None to give up now (S4-03).

    Without a Retry-After: backoff_s, 2 x backoff_s, 4 x backoff_s, ... With one: the longer of
    the backoff and the server's wait. A server wait over max_retry_after_s gives up at once:
    a user should not sit through it, and a fallback model can answer instead (decision 40).
    """
    wait = backoff_s * 2 ** (attempts - 1)
    if retry_after_s is None:
        return wait
    if max_retry_after_s is not None and retry_after_s > max_retry_after_s:
        return None
    return max(wait, retry_after_s)


def _next_wait(
    e: AttemptFailed,
    attempts: int,
    max_retries: int,
    backoff_s: float,
    max_retry_after_s: float | None,
) -> float:
    """The wait before the next attempt; raises ModelCallError when there is none."""
    if not e.retryable:
        raise ModelCallError(str(e), e.status, attempts) from e
    if attempts > max_retries:
        message = f"{e} (gave up after {attempts} attempts)"
        raise ModelCallError(message, e.status, attempts, transient=True) from e
    wait = retry_wait(attempts, backoff_s, e.retry_after_s, max_retry_after_s)
    if wait is None:
        message = (
            f"{e} (Retry-After {e.retry_after_s:g} s is over the {max_retry_after_s:g} s limit; "
            f"gave up after {attempts} attempts)"
        )
        raise ModelCallError(message, e.status, attempts, transient=True) from e
    return wait


def call_with_retry(
    attempt: Callable[[], T],
    max_retries: int,
    backoff_s: float,
    sleep: Callable[[float], None] = time.sleep,
    max_retry_after_s: float | None = None,
) -> tuple[T, float, float, int]:
    """Run attempt() until it succeeds; return (data, latency_s, total_s, attempts).

    A retryable failure waits as `retry_wait` says between tries.
    """
    start = time.perf_counter()
    attempts = 0
    while True:
        attempts += 1
        attempt_start = time.perf_counter()
        try:
            data = attempt()
        except AttemptFailed as e:
            sleep(_next_wait(e, attempts, max_retries, backoff_s, max_retry_after_s))
            continue
        now = time.perf_counter()
        return data, now - attempt_start, now - start, attempts


async def acall_with_retry(
    attempt: Callable[[], Awaitable[T]],
    max_retries: int,
    backoff_s: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    max_retry_after_s: float | None = None,
) -> tuple[T, float, float, int]:
    """`call_with_retry` for the async client (S4-03): the same rules, awaiting each attempt."""
    start = time.perf_counter()
    attempts = 0
    while True:
        attempts += 1
        attempt_start = time.perf_counter()
        try:
            data = await attempt()
        except AttemptFailed as e:
            await sleep(_next_wait(e, attempts, max_retries, backoff_s, max_retry_after_s))
            continue
        now = time.perf_counter()
        return data, now - attempt_start, now - start, attempts

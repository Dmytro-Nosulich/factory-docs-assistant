"""Server-sent events for `POST /v1/ask/stream` (S4-06).

The agent request runs as its own asyncio task. Its `on_event` callback (agent.AgentEvent) puts
the events a client may see into a queue, and the response generator sends them as they come:
- `step` {step, kind}: a model call starts (kind tool_step, wrap_up or repair);
- `tool` {step, name, status, duration_s}: a tool returned (never its content);
- `token` {step, kind, text}: a piece of a reply. Tokens are provisional: a tool step can stream
  text before its tool calls, and a repair replaces an answer whose citations failed.
When the task ends, exactly one terminal event follows: `done` (the checked answer, as the JSON
route returns it) or `error` (the error envelope plus retry_after_s). The caller's `finish`
decides which.

S4-13: with a `guardrails.TokenGuard`, token text passes through it, so the request's canary
(and our data marker text) is never sent: a full match becomes `[withheld]`, and a tail that
could be the start of one is held until the next piece, a `step` or `tool` event, or the end of
the request. The output checks then decide on the whole answer (`done`).

`usage` events (tokens and cost of each model call that returned) are not sent: a `Tally` keeps
them, with the steps and tools, for a request that never finishes. When the client disconnects,
Starlette cancels this generator (uvicorn reports ASGI spec 2.3, so Starlette listens for
`http.disconnect`); `finally` then cancels the agent task, waits for its cleanup (the MCP server
is stopped) and hands the tally to the caller's `stopped`, which writes a small trace and adds
its cost to the key's daily budget and the stage 4 guard (S4-09). `finish` and `stopped` are
async, because that cost goes to Redis. A model call cut off mid-stream reports no usage, so
its cost is missing.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio

from factory_docs.agent import AgentEvent, EventCallback
from factory_docs.guardrails import TokenGuard

log = logging.getLogger("factory_docs.service")

FORWARDED = ("step", "tool", "token")  # the agent events a client sees
CANCEL_WAIT_S = 10.0  # how long a cancelled agent task may take to clean up
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

Finish = Callable[[Any, BaseException | None, "Tally"], Awaitable[tuple[str, dict]]]
Stopped = Callable[["Tally"], Awaitable[None]]


def sse(kind: str, data: dict) -> str:
    """One server-sent event: its name and one line of JSON (non-ASCII kept as is)."""
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@dataclass
class Tally:
    """What a request has done so far, from its events: the steps (model calls with their
    tokens and cost, and the tools each one led to) and the totals."""

    started: float = field(default_factory=time.perf_counter)
    steps: list[dict] = field(default_factory=list)
    model_calls: int = 0
    tokens: int = 0
    cost_usd: float = 0.0

    def add(self, event: AgentEvent) -> None:
        if event.kind == "step":
            self.steps.append({"step": event.step, "kind": event.data["kind"], "tools": []})
        elif event.kind == "usage":
            self.model_calls += 1
            self.tokens += event.data["tokens"]
            self.cost_usd += event.data["cost_usd"]
            if self.steps and self.steps[-1]["step"] == event.step:
                self.steps[-1] |= {
                    "tokens": event.data["tokens"],
                    "cost_usd": round(event.data["cost_usd"], 8),
                    "ttft_s": event.data["ttft_s"],
                }
        elif event.kind == "tool" and self.steps:
            self.steps[-1]["tools"].append(dict(event.data))

    def totals(self) -> dict:
        return {
            "model_calls": self.model_calls,
            "tool_calls": sum(len(s["tools"]) for s in self.steps),
            "tokens": self.tokens,
            "cost_usd": round(self.cost_usd, 8),
            "elapsed_s": round(time.perf_counter() - self.started, 3),
        }


async def event_stream(
    run: Callable[[EventCallback], Awaitable[Any]],
    finish: Finish,
    stopped: Stopped,
    guard: TokenGuard | None = None,
) -> AsyncIterator[str]:
    """The SSE text of one request. run(on_event): the agent request. finish(result, error,
    tally): the terminal event's name and data, from the request's result or its exception.
    stopped(tally): the request did not finish (the client went away). guard: keeps secrets
    out of the tokens (S4-13; module docstring)."""
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    tally = Tally()
    last_token: dict = {}  # step and kind of the last token, for text the guard gives back

    def release() -> None:
        """Send what the guard held back, as a token of the reply it came from."""
        if guard is not None and last_token and (held := guard.flush()):
            queue.put_nowait(sse("token", last_token | {"text": held}))

    async def on_event(event: AgentEvent) -> None:
        tally.add(event)
        if event.kind not in FORWARDED:
            return
        if guard is not None and event.kind == "token":
            last_token.update(step=event.step, kind=event.data["kind"])
            if text := guard.feed(event.data["text"]):
                queue.put_nowait(sse("token", {"step": event.step, **event.data, "text": text}))
            return
        release()
        queue.put_nowait(sse(event.kind, {"step": event.step, **event.data}))

    task = asyncio.create_task(run(on_event))
    task.add_done_callback(lambda _: queue.put_nowait(None))  # after every event of the task
    try:
        while (item := await queue.get()) is not None:
            yield item
        if guard is not None and last_token and (held := guard.flush()):
            yield sse("token", last_token | {"text": held})
        error = task.exception()
        result = None if error is not None else task.result()
        kind, data = await finish(result, error, tally)
        yield sse(kind, data)
    finally:
        if not task.done():
            task.cancel()
            # The generator itself is being cancelled: shield the wait, or it is cut at once.
            with anyio.move_on_after(CANCEL_WAIT_S, shield=True):
                try:
                    await task
                except BaseException:  # noqa: BLE001 - the task's CancelledError, or its error
                    pass
            # Shielded on its own: the stopped trace and its cost (S4-09) are still recorded.
            with anyio.move_on_after(CANCEL_WAIT_S, shield=True):
                await stopped(tally)

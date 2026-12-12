"""Model fallback for the service, S4-15 (decision 40): when the primary model fails, the rest of
the request goes to a fallback model from another vendor.

`FallbackClient` is built per request around the two shared async clients (the lifespan opens
both). It is the client `run_agent` and the session summary call see, with the same
`chat_with_tools` and `complete`:
- every call goes to the primary until a call fails with a *transient* `ModelCallError` (a
  timeout, a network error, 408, 429 or 5xx that outlasted the primary's retries, or a
  Retry-After over the limit; models.ModelCallError). Then the same call is repeated on the
  fallback, and every later call of the request goes there too, so one answer is not written by
  two models in turns;
- a failure the request causes (400), one the same key meets on any model (402 credit), a
  malformed reply, or a stream cut after tokens were sent is raised unchanged: the fallback
  would fail the same way, or the user has already seen tokens;
- a failure of the fallback is raised as before, so the run ends with `model_error`, and the
  service decides between a degraded answer and 503 (service.app).

`Breaker` (user's choice, 2026-12-12): after a primary failure, the process skips the primary for
`[fallback] cooldown_s`, so during an outage each request does not wait through the primary's
retries again (about 14 s with the `[openrouter]` backoff). It is kept in memory: the API and
each worker have their own. After the cooldown the next request tries the primary again.

`prices` follows the model that answers, so the agent's limit check prices the next call
correctly after a switch. `record()` is the trace's `fallback` block. With no fallback configured
(`[fallback] model` empty), the client only records the primary's errors, so the service can still
tell a transient failure (degraded answer) from another one.

S4-16: each call to one of the two clients is a `model.attempt` span (factory_docs.tracing) with
the model key and its role, inside the agent's `model.call`. So a trace shows the primary's
retries and then the fallback's answer as two timed parts of one call.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from factory_docs.agent import Prices
from factory_docs.models import ModelCallError
from factory_docs.tracing import span

log = logging.getLogger("factory_docs.fallback")


@dataclass
class Breaker:
    """Skip the primary for cooldown_s after it failed (one per process)."""

    cooldown_s: float
    clock: Callable[[], float] = time.monotonic
    open_until: float = 0.0

    def is_open(self) -> bool:
        return self.clock() < self.open_until

    def trip(self) -> None:
        self.open_until = self.clock() + self.cooldown_s


@dataclass(frozen=True)
class FallbackSetup:
    """What a request needs to fall back: the shared fallback client (None: no fallback
    configured), its model key, slug and prices, the process's breaker, the injected model faults
    (model_faults; empty in a normal run) and a label for the log lines (the trace ID)."""

    client: object | None
    model_key: str | None = None
    slug: str | None = None
    prices: Prices | None = None
    breaker: Breaker | None = None
    primary_faults: tuple[str, ...] = ()
    fallback_faults: tuple[str, ...] = ()
    label: str = ""


class ActivePrices:
    """`Prices` of whichever model answers now (the agent's limit check and cost fallback)."""

    def __init__(self, client: "FallbackClient"):
        self.client = client

    def usd(self, prompt_tokens: int, completion_tokens: int) -> float:
        return self.client.active_prices.usd(prompt_tokens, completion_tokens)


@dataclass
class _State:
    calls: int = 0
    used: bool = False
    from_call: int | None = None
    reason: str | None = None  # primary_failed | breaker_open
    errors: list[dict] = field(default_factory=list)


class FallbackClient:
    def __init__(self, primary, primary_key: str, primary_prices: Prices, setup: FallbackSetup):
        self.primary = primary
        self.primary_key = primary_key
        self.primary_prices = primary_prices
        self.setup = setup
        self.state = _State()
        self.prices = ActivePrices(self)

    @property
    def configured(self) -> bool:
        return self.setup.client is not None

    @property
    def active_prices(self) -> Prices:
        if self.state.used and self.setup.prices is not None:
            return self.setup.prices
        return self.primary_prices

    async def chat_with_tools(self, messages, tools, tool_choice="auto", **kwargs):
        return await self._call("chat_with_tools", messages, tools, tool_choice, **kwargs)

    async def complete(self, messages, schema, *args, **kwargs):
        return await self._call("complete", messages, schema, *args, **kwargs)

    async def _call(self, method: str, *args, **kwargs):
        s = self.state
        s.calls += 1
        if not s.used:
            breaker = self.setup.breaker
            if self.configured and breaker is not None and breaker.is_open():
                self._switch("breaker_open")
            else:
                try:
                    with span("model.attempt", model=self.primary_key, role="primary"):
                        return await getattr(self.primary, method)(*args, **kwargs)
                except ModelCallError as e:
                    self._error(self.primary_key, e)
                    if not (e.transient and self.configured):
                        raise
                    if breaker is not None:
                        breaker.trip()
                    self._switch("primary_failed")
        try:
            with span(
                "model.attempt", model=self.setup.model_key, role="fallback", reason=s.reason
            ):
                return await getattr(self.setup.client, method)(*args, **kwargs)
        except ModelCallError as e:
            self._error(self.setup.model_key, e)
            log.warning(
                "fallback model %s failed too, trace_id=%s: %s",
                self.setup.model_key,
                self.setup.label,
                e,
            )
            raise

    def _switch(self, reason: str) -> None:
        s = self.state
        s.used, s.from_call, s.reason = True, s.calls, reason
        log.warning(
            "model fallback: %s -> %s (%s) at call %d, trace_id=%s",
            self.primary_key,
            self.setup.model_key,
            reason,
            s.calls,
            self.setup.label,
        )

    def _error(self, model_key: str | None, e: ModelCallError) -> None:
        self.state.errors.append(
            {
                "model_key": model_key,
                "call": self.state.calls,
                "status": e.status,
                "transient": e.transient,
                "attempts": e.attempts,
                "message": str(e)[:500],
            }
        )

    def record(self) -> dict:
        """The trace's `fallback` block."""
        s = self.state
        return {
            "configured": self.configured,
            "model_key": self.setup.model_key,
            "slug": self.setup.slug,
            "used": s.used,
            "from_call": s.from_call,
            "reason": s.reason,
            "errors": list(s.errors),
            "model_faults": {
                "primary": list(self.setup.primary_faults),
                "fallback": list(self.setup.fallback_faults),
            },
        }


def transient_failure(trace: dict) -> bool:
    """Whether a run's last model error was transient (the provider's at that moment), from the
    trace's `fallback` block; False when the trace has none."""
    errors = (trace.get("fallback") or {}).get("errors") or []
    return bool(errors) and bool(errors[-1].get("transient"))


def fallback_used(trace: dict) -> bool:
    return bool((trace.get("fallback") or {}).get("used"))

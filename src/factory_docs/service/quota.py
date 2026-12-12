"""Rate limit, daily budget per API key, and the stage 4 guard, all in Redis (S4-09).

The limits sit in Redis, not in the process, so the API and (S4-10) the worker share them:
- **Rate limit:** a fixed 60 s window per key. `fd:<key>:rate:<minute index>` is the counter.
  `INCRBY` and `EXPIRE` run in one `MULTI`, so the counter never lives on without a TTL. A new
  minute means a new key, and the TTL only cleans up. Over `requests_per_minute`, the answer
  is 429 `rate_limited`, and `Retry-After` gives the seconds until the window ends. A refused
  request still counts in its window, as usual for a fixed window. Across a minute boundary a
  key can send up to 2 x the limit in 60 s; a sliding window would close that, at the cost of
  a sorted set per key.
- **Daily budget:** `fd:<key>:spent:<UTC date>` adds the real cost of every request with
  `INCRBYFLOAT` once the request is done (`charge`), and the next request checks it first
  (`admit`). At or over `daily_usd`, the answer is 429 `daily_budget_exhausted` until
  midnight UTC. Because the cost is known only afterwards, parallel requests can each go over
  the budget, each by at most one request's `[agent] max_usd`.
- **Stage 4 guard (decision 42):** `fd:_guard:spent_usd` is the total of the service. When the
  key is missing (the first start, or a Redis that lost its data), it is seeded from the logs
  in `[api] results_dir` with `SET NX`, so two processes that seed at once agree. Then every
  charge adds to it. At or over `[api] stop_at_usd`, the answer is 503 `budget_exhausted`. A
  `_` cannot start an API key name (config `KEY_NAME`), so this key cannot clash with one.

A job of N questions (S4-10) calls `admit(n=N)` when it is submitted, and the worker calls
`admit(n=0)` before each question (the budget checks only, no rate slot) and charges each
question's cost (service.app.answer_question).
"""

import asyncio
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from redis.asyncio import Redis

from factory_docs.agent import logs_under, spent_in
from factory_docs.config import ApiKeySettings
from factory_docs.service.errors import ApiError
from factory_docs.service.state import PREFIX, Keys
from factory_docs.tracing import span

WINDOW_S = 60
DAY_S = 86400
GUARD_KEY = f"{PREFIX}:_guard:spent_usd"
GUARD_MESSAGE = "The service has reached its spending limit; the operator must raise it."


def day_of(now: float) -> str:
    """The UTC date of a time, as the day key spells it."""
    return datetime.fromtimestamp(now, UTC).date().isoformat()


def seconds_left(now: float, period_s: int) -> int:
    """Whole seconds until the current period ends (at least 1, for `Retry-After`)."""
    return max(1, math.ceil(period_s - now % period_s))


def as_usd(value: str | None) -> float:
    return float(value) if value is not None else 0.0


@dataclass
class Guard:
    """The stage 4 guard: the service's total spend in Redis, seeded from the logs."""

    redis: Redis
    limit_usd: float
    results_dir: Path

    async def seed(self) -> None:
        """Store the logs' total when the key is missing (never overwrites a total)."""
        if await self.redis.exists(GUARD_KEY):
            return
        total = await asyncio.to_thread(lambda: spent_in(logs_under(self.results_dir)))
        await self.redis.set(GUARD_KEY, repr(total), nx=True)

    async def total(self) -> float:
        await self.seed()
        return as_usd(await self.redis.get(GUARD_KEY))

    async def reached(self) -> bool:
        return await self.total() >= self.limit_usd


@dataclass
class Quota:
    """One API key's limits. clock: seconds since the epoch (tests move it)."""

    redis: Redis
    caller: str
    limits: ApiKeySettings
    guard: Guard
    clock: Callable[[], float] = time.time
    keys: Keys = field(init=False)

    def __post_init__(self) -> None:
        self.keys = Keys(self.caller)

    async def admit(self, n: int = 1) -> None:
        """Count n requests in this minute's window and check the three limits; raises ApiError
        503 `budget_exhausted` or 429 `rate_limited` / `daily_budget_exhausted`. n=0 checks
        the budgets only. The check is a `quota.admit` span (S4-16)."""
        with span("quota.admit", n=n):
            await self._admit(n)

    async def _admit(self, n: int) -> None:
        await self.guard.seed()
        now = self.clock()
        rate_key = self.keys.rate(int(now // WINDOW_S))
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.incrby(rate_key, n)
            pipe.expire(rate_key, 2 * WINDOW_S)
            pipe.get(self.keys.spent(day_of(now)))
            pipe.get(GUARD_KEY)
            count, _, day_usd, total_usd = await pipe.execute()
        if as_usd(total_usd) >= self.guard.limit_usd:
            raise ApiError(503, "budget_exhausted", GUARD_MESSAGE)  # waiting does not help
        if n > 0 and int(count) > self.limits.requests_per_minute:
            limit = self.limits.requests_per_minute
            message = f"This API key may send {limit} requests per minute; try again later."
            raise ApiError(429, "rate_limited", message, None, seconds_left(now, WINDOW_S))
        if as_usd(day_usd) >= self.limits.daily_usd:
            message = (
                f"This API key has used its daily budget of ${self.limits.daily_usd:g}; "
                "it resets at midnight UTC."
            )
            raise ApiError(429, "daily_budget_exhausted", message, None, seconds_left(now, DAY_S))

    async def charge(self, cost_usd: float) -> None:
        """Add a finished request's real cost to the key's day and to the guard total."""
        if cost_usd <= 0:
            return
        await self.guard.seed()
        day_key = self.keys.spent(day_of(self.clock()))
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.incrbyfloat(day_key, cost_usd)
            pipe.expire(day_key, 2 * DAY_S)
            pipe.incrbyfloat(GUARD_KEY, cost_usd)
            await pipe.execute()

    async def spent_today(self) -> float:
        return as_usd(await self.redis.get(self.keys.spent(day_of(self.clock()))))

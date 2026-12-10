"""Service state in Redis (S4-07): sessions, long-term memory and the session lock.

Redis replaces the stage 3 files for the service, so the API and (S4-10) the worker share one
state, and the files' known limit ("one process at a time, no lock") is closed:
- one client, `redis.asyncio`, created once in the lifespan (decision 32: no sync call inside
  `async def`); `REDIS_URL` in the environment wins over `[api] redis_url` (compose sets it);
- every key starts with `fd:<API key name>:`, so keys never see each other's sessions, memory
  or actions (`Keys`);
- long-term memory is one hash per API key, field = entry key, value = the entry as JSON. A
  request reads a snapshot (`HGETALL`) and the agent's `remember_fact` writes to that snapshot
  (it runs in a thread, with no Redis call). After the request only the difference is written
  back (`HSET` for a new or changed entry, `HDEL` for an expired one that nobody rewrote
  meanwhile, in one `WATCH`/`MULTI` transaction), so a parallel request of the same key that
  stored another fact keeps it;
- a session is one JSON string (the stage 3 file's content), which expires `session_ttl_days`
  after its last turn;
- `SessionLock`: one request at a time per session. A dialog turn reads the session, runs the
  agent for up to `request_timeout_s` and writes the session with its new turn; without the lock,
  two parallel requests both read the same turns and the second write loses the first turn.

We do not use redis-py's `Lock`: it releases through a Lua script, which fakeredis (the tests'
in-memory Redis) runs only with an extra package. Ours is `SET NX PX` with a random token, and
a release that deletes the key only while it still holds our token (`WATCH`/`MULTI`).
"""

import asyncio
import json
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

import anyio
from redis.asyncio import Redis
from redis.exceptions import WatchError

from factory_docs.config import Config
from factory_docs.memory import (
    Clock,
    Entry,
    LongTermStore,
    Session,
    check_session_name,
    entry_dict,
    session_dict,
    session_from_dict,
    stamp,
    utc_now,
)
from factory_docs.service.errors import ApiError

ENV_NAME = "REDIS_URL"
PREFIX = "fd"
LOCK_POLL_S = 0.05
WRITE_ATTEMPTS = 5  # WATCH retries when another request changed the memory hash meanwhile


def redis_url(config: Config) -> str:
    return os.environ.get(ENV_NAME) or config.api.redis_url


def open_redis(config: Config, socket_timeout: float = 5) -> Redis:
    """The client (no connection yet: redis-py connects on the first command). Short timeouts,
    so a Redis that is down is a quick 503, not a hanging request. The S4-10 worker passes a
    socket_timeout above its blocking wait on the queue."""
    return Redis.from_url(
        redis_url(config),
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=socket_timeout,
    )


class Keys:
    """The Redis keys of one API key."""

    def __init__(self, caller: str):
        self.base = f"{PREFIX}:{caller}"

    @property
    def memory(self) -> str:
        return f"{self.base}:mem"

    def session(self, name: str) -> str:
        return f"{self.base}:session:{check_session_name(name)}"

    def lock(self, name: str) -> str:
        return f"{self.base}:lock:session:{check_session_name(name)}"

    def action(self, action_id: str) -> str:
        return f"{self.base}:action:{action_id}"

    def ticket(self, idempotency_key: str) -> str:
        return f"{self.base}:ticket:{idempotency_key}"

    def decision(self, action_id: str) -> str:
        return f"{self.base}:decision:{action_id}"

    def rate(self, window: int) -> str:
        """The request counter of one 60 s window (S4-09, service.quota)."""
        return f"{self.base}:rate:{window}"

    def spent(self, day: str) -> str:
        """The key's spend on one UTC day, as YYYY-MM-DD (S4-09, service.quota)."""
        return f"{self.base}:spent:{day}"

    def job(self, job_id: str) -> str:
        """A background job's record (S4-10, service.jobs)."""
        return f"{self.base}:job:{job_id}"


# --- the session lock ---------------------------------------------------------------------


class SessionLock:
    """One request at a time in a session. acquire waits up to wait_s, polling `SET NX PX`,
    then raises 409 `session_busy`; the key expires after ttl_s if the holder died. release is
    safe to call twice and is shielded, so a cancelled request (a client that disconnected)
    still frees the session."""

    def __init__(
        self,
        redis: Redis,
        key: str,
        ttl_s: int,
        wait_s: float,
        retry_after_s: int,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.redis = redis
        self.key = key
        self.ttl_ms = int(ttl_s * 1000)
        self.wait_s = wait_s
        self.retry_after_s = retry_after_s
        self.clock = clock
        self.token = secrets.token_hex(16)
        self.held = False

    async def acquire(self) -> None:
        deadline = self.clock() + self.wait_s
        while True:
            if await self.redis.set(self.key, self.token, nx=True, px=self.ttl_ms):
                self.held = True
                return
            if self.clock() >= deadline:
                raise ApiError(
                    409,
                    "session_busy",
                    "Another request in this session is still running; try again when it ends.",
                    None,
                    self.retry_after_s,
                )
            await asyncio.sleep(LOCK_POLL_S)

    async def release(self) -> None:
        if not self.held:
            return
        self.held = False
        with anyio.CancelScope(shield=True):
            async with self.redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(self.key)
                    if await pipe.get(self.key) == self.token:
                        pipe.multi()
                        pipe.delete(self.key)
                        await pipe.execute()
                    else:  # expired and taken by another request: not ours to delete
                        await pipe.unwatch()
                except WatchError:  # changed between GET and EXEC: no longer ours
                    pass

    async def __aenter__(self) -> "SessionLock":
        await self.acquire()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.release()


# --- long-term memory and sessions ----------------------------------------------------------


def entry_json(entry: Entry) -> str:
    return json.dumps(entry_dict(entry), ensure_ascii=False, sort_keys=True)


class SnapshotEntries:
    """A LongTermStore backend over a snapshot of the memory hash: reads and writes stay in
    memory; `initial` is what Redis held, so the caller can write back only the difference."""

    def __init__(self, entries: list[Entry], location: str):
        self.entries = list(entries)
        self.location = location
        self.initial = {e.key: entry_json(e) for e in entries}

    def read(self) -> list[Entry]:
        return list(self.entries)

    def write(self, entries: list[Entry]) -> None:
        self.entries = list(entries)


@dataclass
class RedisMemory:
    """agent_request.MemoryBackend for one API key: long-term memory and sessions in Redis."""

    redis: Redis
    keys: Keys
    session_ttl_s: int
    clock: Clock = utc_now

    @property
    def location(self) -> str:
        return f"redis:{self.keys.base}"

    async def load_store(self) -> LongTermStore:
        """The memory hash as a store; expired entries are dropped from the snapshot (and from
        Redis by save_store). Entries are ordered by creation, as the file keeps them."""
        raw = await self.redis.hgetall(self.keys.memory)
        entries = sorted(
            (Entry(**json.loads(v)) for v in raw.values()), key=lambda e: (e.created_at, e.key)
        )
        backend = SnapshotEntries(entries, f"redis:{self.keys.memory}")
        return LongTermStore(clock=self.clock, backend=backend)

    async def save_store(self, store: LongTermStore) -> None:
        backend = store.backend
        if not isinstance(backend, SnapshotEntries):
            raise TypeError("save_store needs a store from load_store")
        now = {e.key: entry_json(e) for e in backend.entries}
        changed = {k: v for k, v in now.items() if backend.initial.get(k) != v}
        removed = [k for k in backend.initial if k not in now]
        if not changed and not removed:
            return
        key = self.keys.memory
        for _ in range(WRITE_ATTEMPTS):
            async with self.redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(key)
                    current = await pipe.hmget(key, removed) if removed else []
                    # delete only what is still the value we read: a parallel request may have
                    # stored a new entry under the same key meanwhile
                    pairs = zip(removed, current, strict=True)
                    gone = [k for k, v in pairs if v == backend.initial[k]]
                    pipe.multi()
                    if changed:
                        pipe.hset(key, mapping=changed)
                    if gone:
                        pipe.hdel(key, *gone)
                    await pipe.execute()
                    backend.initial = now
                    return
                except WatchError:
                    continue
        raise RuntimeError(f"memory of {self.keys.base}: too many concurrent writes")

    async def find_session(self, name: str) -> Session | None:
        """The stored session, or None."""
        raw = await self.redis.get(self.keys.session(name))
        if raw is None:
            return None
        return session_from_dict(name, json.loads(raw), label=f"redis:{self.keys.session(name)}")

    async def open(self, session: str | None) -> tuple[LongTermStore, Session | None]:
        store = await self.load_store()
        if session is None:
            return store, None
        found = await self.find_session(session)
        if found is None:
            label = f"redis:{self.keys.session(session)}"
            found = Session(session, None, created_at=stamp(self.clock()), label=label)
        return store, found

    async def save(self, store: LongTermStore, session: Session | None) -> None:
        await self.save_store(store)
        if session is not None:
            value = json.dumps(session_dict(session), ensure_ascii=False)
            await self.redis.set(self.keys.session(session.name), value, ex=self.session_ttl_s)

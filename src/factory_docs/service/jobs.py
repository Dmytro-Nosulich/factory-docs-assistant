"""Background jobs in Redis (S4-10, decision 35): the job records and a reliable queue.

A job is a batch of questions that a worker (factory_docs.worker) answers one by one, as
`/v1/ask` would. Everything about it lives in Redis, so an API restart loses nothing and any
worker can pick a job up:
- `fd:<key>:job:<job_id>`: the job record as JSON (`new_job`), scoped to the API key, so another
  key's job is 404 as for actions. A finished job expires `[jobs] ttl_hours` later;
- `fd:_jobs:queue`: a list of `<key>/<job_id>` items (a key name cannot hold `/`). The API
  pushes on the left, and a worker takes the oldest from the right;
- `fd:_jobs:processing:<worker_id>`: each worker's own list. `BLMOVE` moves an item from the
  queue into it in one step, so an item is always in exactly one list, and a worker that dies
  mid-job leaves the item where another worker can find it;
- `fd:_jobs:workers` (a set) and `fd:_jobs:alive:<worker_id>` (a key with a TTL): the heartbeat.
  A worker refreshes its `alive` key every `heartbeat_s`. When the key has expired, the worker
  is taken for dead, and the next worker to `reap` moves each of its items back to the queue
  (or fails the job when `max_attempts` workers already started it).

A `_` cannot start an API key name, so the `_jobs` keys never clash with a key's own.

Every write of a record is a `WATCH`/`MULTI` transaction. A worker's write names the worker
(`owner`), so a worker that was only slow, was taken for dead and lost its job, cannot write
into the job after another worker took it over (`LostJob`). Each answered question is saved
at once, so `GET /v1/jobs/{id}` shows the progress, and a job that is taken over resumes after
the last answered question instead of paying for the answers again.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import WatchError

from factory_docs.config import JobSettings
from factory_docs.memory import Clock, stamp, utc_now
from factory_docs.service.state import PREFIX, Keys

JOBS = f"{PREFIX}:_jobs"
QUEUE = f"{JOBS}:queue"
WORKERS = f"{JOBS}:workers"
QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
FINISHED = (DONE, FAILED)
WRITE_ATTEMPTS = 5


def processing_key(worker_id: str) -> str:
    return f"{JOBS}:processing:{worker_id}"


def alive_key(worker_id: str) -> str:
    return f"{JOBS}:alive:{worker_id}"


def item_of(caller: str, job_id: str) -> str:
    """A queue item: the API key's name and the job ID."""
    return f"{caller}/{job_id}"


def parse_item(item: str) -> tuple[str, str]:
    caller, _, job_id = item.partition("/")
    return caller, job_id


def record_key(item: str) -> str:
    caller, job_id = parse_item(item)
    return Keys(caller).job(job_id)


class LostJob(Exception):
    """This worker no longer owns the job: it was taken for dead, and the job was requeued."""


def new_job(
    caller: str, groups: list[str], questions: list[str], limits: dict | None, now: str
) -> dict:
    """A queued job's record. groups: the key's access groups when the job was submitted.
    attempts: how many workers started it. results: one per answered question, in order."""
    return {
        "job_id": uuid4().hex,
        "caller": caller,
        "groups": list(groups),
        "questions": list(questions),
        "limits": limits,
        "status": QUEUED,
        "total": len(questions),
        "done": 0,
        "results": [],
        "attempts": 0,
        "worker": None,
        "created_at": now,
        "started_at": None,
        "finished_at": None,
        "error": None,
    }


def error_of(code: str, message: str, details: list | None = None) -> dict:
    return {"code": code, "message": message, "details": details}


@dataclass
class JobStore:
    """The job records and the queue (module docstring)."""

    redis: Redis
    settings: JobSettings
    clock: Clock = utc_now

    def now(self) -> str:
        return stamp(self.clock())

    # --- the API side ---

    async def submit(
        self, caller: str, groups: list[str], questions: list[str], limits: dict | None
    ) -> dict:
        """Store a new job and queue it, in one transaction."""
        record = new_job(caller, groups, questions, limits, self.now())
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(Keys(caller).job(record["job_id"]), json.dumps(record, ensure_ascii=False))
            pipe.lpush(QUEUE, item_of(caller, record["job_id"]))
            await pipe.execute()
        return record

    async def get(self, caller: str, job_id: str) -> dict | None:
        raw = await self.redis.get(Keys(caller).job(job_id))
        return json.loads(raw) if raw is not None else None

    # --- the worker side ---

    async def beat(self, worker_id: str) -> None:
        """Register the worker and refresh its heartbeat."""
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.sadd(WORKERS, worker_id)
            pipe.set(alive_key(worker_id), "1", ex=self.settings.heartbeat_ttl_s)
            await pipe.execute()

    async def leave(self, worker_id: str) -> None:
        """A worker that stops. With an empty list it unregisters; with a job still in its list
        (a forced stop) it only stops beating, so the next reap requeues that job."""
        if await self.redis.llen(processing_key(worker_id)) == 0:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.srem(WORKERS, worker_id)
                pipe.delete(alive_key(worker_id), processing_key(worker_id))
                await pipe.execute()
        else:
            await self.redis.delete(alive_key(worker_id))

    async def own(self, worker_id: str) -> str | None:
        """A job already in this worker's list (one it took before a Redis error), or None."""
        return await self.redis.lindex(processing_key(worker_id), -1)

    async def claim(self, worker_id: str, timeout_s: float) -> str | None:
        """Take the oldest queued job into this worker's list, waiting up to timeout_s."""
        return await self.redis.blmove(QUEUE, processing_key(worker_id), timeout_s, "RIGHT", "LEFT")

    async def start(self, item: str, worker_id: str) -> dict | None:
        """Mark a claimed job running under this worker and count the attempt. Returns the
        record (a finished one unchanged), or None when it has expired."""

        def change(record: dict) -> bool:
            if record["status"] in FINISHED:
                return False
            record.update(
                status=RUNNING,
                worker=worker_id,
                attempts=record["attempts"] + 1,
                started_at=self.now(),
                error=None,
            )
            return True

        return await self.update(item, change)

    async def add_result(self, item: str, worker_id: str, result: dict) -> dict | None:
        def change(record: dict) -> bool:
            record["results"].append(result)
            record["done"] = len(record["results"])
            return True

        return await self.update(item, change, owner=worker_id)

    async def finish(
        self, item: str, worker_id: str, status: str, error: dict | None = None
    ) -> dict | None:
        """End the job (done or failed) and take it out of this worker's list."""

        def change(record: dict) -> bool:
            record.update(status=status, finished_at=self.now(), error=error)
            return True

        def then(pipe) -> None:
            pipe.lrem(processing_key(worker_id), 1, item)

        return await self.update(item, change, owner=worker_id, then=then)

    async def release(self, item: str, worker_id: str) -> dict | None:
        """Put a job back at the head of the queue when the worker stops on purpose; this
        attempt is not counted."""

        def change(record: dict) -> bool:
            record.update(status=QUEUED, worker=None, attempts=max(0, record["attempts"] - 1))
            return True

        def then(pipe) -> None:
            pipe.lrem(processing_key(worker_id), 1, item)
            pipe.rpush(QUEUE, item)

        return await self.update(item, change, owner=worker_id, then=then)

    async def drop(self, item: str, worker_id: str) -> None:
        """Take an item out of this worker's list (its job is finished or expired)."""
        await self.redis.lrem(processing_key(worker_id), 1, item)

    async def reap(self, worker_id: str) -> list[tuple[str, str]]:
        """Requeue (or fail) the jobs of every dead worker; returns (item, outcome) pairs. Each
        item is first moved into this worker's own list (one atomic LMOVE), so two workers that
        reap at once never handle the same item, and a reaper that dies leaves it findable."""
        outcomes = []
        for other in await self.redis.smembers(WORKERS):
            if other == worker_id or await self.redis.exists(alive_key(other)):
                continue
            dead = processing_key(other)
            mine = processing_key(worker_id)
            while (item := await self.redis.lmove(dead, mine, "RIGHT", "LEFT")) is not None:
                outcomes.append((item, await self.requeue_or_fail(item, worker_id)))
            await self.redis.srem(WORKERS, other)
        return outcomes

    async def requeue_or_fail(self, item: str, worker_id: str) -> str:
        """Back to the queue while fewer than max_attempts workers started the job; failed
        after that. The item is in this (the reaping) worker's list."""
        outcome = {"value": "dropped"}  # the record is gone or the job had finished

        def change(record: dict) -> bool:
            if record["status"] in FINISHED:
                return False
            if record["attempts"] >= self.settings.max_attempts:
                message = (
                    f"The job's worker stopped {record['attempts']} times; it was not run again. "
                    "Submit it again to answer the remaining questions."
                )
                record.update(
                    status=FAILED,
                    worker=None,
                    finished_at=self.now(),
                    error=error_of("worker_lost", message),
                )
                outcome["value"] = FAILED
            else:
                record.update(status=QUEUED, worker=None)
                outcome["value"] = "requeued"
            return True

        def then(pipe) -> None:
            pipe.lrem(processing_key(worker_id), 1, item)
            if outcome["value"] == "requeued":
                pipe.rpush(QUEUE, item)

        await self.update(item, change, then=then)
        return outcome["value"]

    async def update(
        self,
        item: str,
        change: Callable[[dict], bool],
        owner: str | None = None,
        then: Callable | None = None,
    ) -> dict | None:
        """Read the record under WATCH, let `change` edit it in place (False: no write), and
        write it in a MULTI together with the commands `then` adds. owner: raise LostJob when
        the record names another worker. Returns the record, None when it is gone (then
        `then` still runs, so a stale item leaves the lists)."""
        key = record_key(item)
        for _ in range(WRITE_ATTEMPTS):
            async with self.redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(key)
                    raw = await pipe.get(key)
                    record = json.loads(raw) if raw is not None else None
                    if record is not None and owner is not None and record["worker"] != owner:
                        raise LostJob(f"job {item} now belongs to {record['worker']}")
                    write = record is not None and change(record)
                    pipe.multi()
                    if write:
                        value = json.dumps(record, ensure_ascii=False)
                        if record["status"] in FINISHED:
                            pipe.set(key, value, ex=self.settings.ttl_hours * 3600)
                        else:
                            pipe.set(key, value)
                    if then is not None:
                        then(pipe)
                    if write or then is not None:
                        await pipe.execute()
                    return record
                except WatchError:
                    continue
        raise RuntimeError(f"job {item}: too many concurrent writes")

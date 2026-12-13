"""The background job worker (S4-10, decision 35): `python -m factory_docs.worker` (`make worker`).

It opens what the API's lifespan opens (the async model client and, S4-15, the fallback client
with its own breaker, the retriever, Redis) and then
answers queued jobs one at a time, each question as `/v1/ask` answers it
(service.app.answer_question: the answer cache, the agent with the key's groups, the cost
charged to the key's day and the stage 4 guard). Before each question it checks the key's daily
budget and the guard (`admit(n=0)`; the rate slots were taken when the job was submitted). A
budget that runs out stops the job as failed; any other error is that question's result.

Reliability (service.jobs):
- a job is moved from the queue into this worker's own list in one step (`BLMOVE`), and leaves
  it only when it is finished or put back;
- a heartbeat task refreshes this worker's `alive` key every `[jobs] heartbeat_s`. Every loop
  turn first reaps the jobs of workers whose heartbeat has expired: back to the queue, or failed
  once `max_attempts` workers started the job;
- each answer is saved as soon as it is ready, so a job that is taken over resumes after the
  last answered question;
- SIGTERM or Ctrl-C: the current question is finished (its cost is then counted), the job goes
  back to the head of the queue without counting the attempt, and the worker exits. A second
  signal stops at once: the current question is cancelled (what it cost so far is not counted)
  and the job is put back the same way. A worker killed outright (`kill -9`, a crash) is found
  by the heartbeat instead.

Until S4-11 adds the Qdrant server (decision 34), the local index can be open in one process
only, so the worker and `make serve` run in turns.

Metrics (S4-17, service.metrics): the worker is a separate process, so it has its own registry,
served for Prometheus on `[metrics] worker_host:worker_port`. Each job question's finished trace
is counted as the API counts a request (endpoint `job`), and `fd_jobs_total` counts how jobs end
here: done, failed, released (put back on a stop) and, for jobs of dead workers, requeued or
failed. The queue length and the budgets are read from Redis by the API's scrape only.
"""

import argparse
import asyncio
import logging
import os
import secrets
import signal
import socket
import sys
import time
from contextlib import AsyncExitStack
from uuid import uuid4

from prometheus_client import start_http_server
from redis.exceptions import RedisError

from factory_docs.agent_request import mcp_connection
from factory_docs.config import Config, load_config, load_env
from factory_docs.logs import configure as configure_logging
from factory_docs.retriever import IndexNotReady, index_url, open_retriever
from factory_docs.service.app import (
    ConnectMcp,
    Services,
    answer_question,
    open_model_clients,
    quota_for,
    service_config,
)
from factory_docs.service.auth import Caller, KeyRing
from factory_docs.service.cache import index_build_id
from factory_docs.service.errors import INTERNAL_MESSAGE, ApiError
from factory_docs.service.jobs import DONE, FAILED, FINISHED, JobStore, LostJob, error_of
from factory_docs.service.metrics import Metrics, model_slugs
from factory_docs.service.quota import Quota
from factory_docs.service.schemas import AskRequest
from factory_docs.service.state import open_redis
from factory_docs.tracing import request_trace

log = logging.getLogger("factory_docs.worker")


def new_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"


async def wait(stop: asyncio.Event, seconds: float) -> None:
    """Sleep up to `seconds`, waking early when stop is set."""
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        pass


class Worker:
    """Answers jobs from the queue. services: as the API's (client, retriever and redis set);
    connect: how a question starts our MCP server (a test passes a fake)."""

    def __init__(
        self, services: Services, connect: ConnectMcp = mcp_connection, worker_id: str | None = None
    ):
        self.services = services
        self.connect = connect
        self.id = worker_id or new_worker_id()
        self.store = JobStore(services.redis, services.config.jobs)
        self.metrics = services.metrics  # S4-17; None: nothing counted

    def counted(self, outcome: str) -> None:
        if self.metrics is not None:
            self.metrics.job_finished(outcome)

    def observe(self, trace: dict) -> None:
        if self.metrics is not None:
            self.metrics.observe_trace(trace, "job")

    @property
    def settings(self):
        return self.services.config.jobs

    async def run(self, stop: asyncio.Event) -> None:
        """Answer jobs until stop is set (a signal)."""
        await self.store.beat(self.id)
        beats = asyncio.create_task(self.heartbeat())
        log.info("worker %s is waiting for jobs", self.id)
        try:
            while not stop.is_set():
                try:
                    await self.step(stop)
                except RedisError as e:
                    log.error("Redis failed: %r; trying again in %d s", e, self.settings.poll_s)
                    await wait(stop, self.settings.poll_s)
        finally:
            beats.cancel()
            try:
                await self.store.leave(self.id)
            except RedisError as e:
                log.warning("could not unregister worker %s: %r", self.id, e)
            log.info("worker %s stopped", self.id)

    async def heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.settings.heartbeat_s)
            try:
                await self.store.beat(self.id)
            except RedisError as e:
                log.warning("heartbeat failed: %r", e)

    async def step(self, stop: asyncio.Event | None = None, timeout_s: float | None = None):
        """One loop turn: beat, requeue the jobs of dead workers, then answer one job (one this
        worker already holds, else the oldest queued one, waiting up to timeout_s, default
        `[jobs] poll_s`). Returns the job's queue item, or None when there was none."""
        await self.store.beat(self.id)
        for item, outcome in await self.store.reap(self.id):
            log.warning("job %s of a worker that stopped beating: %s", item, outcome)
            self.counted(f"reaped_{outcome}")
        item = await self.store.own(self.id)
        if item is None:
            wait_s = self.settings.poll_s if timeout_s is None else timeout_s
            item = await self.store.claim(self.id, wait_s)
        if item is not None:
            await self.process(item, stop)
        return item

    async def process(self, item: str, stop: asyncio.Event | None = None) -> None:
        try:
            await self.answer_job(item, stop)
        except LostJob as e:
            log.warning("worker %s lost job %s and stops working on it: %s", self.id, item, e)
        except asyncio.CancelledError:
            try:  # a forced stop: back to the queue, this attempt not counted
                await asyncio.shield(self.store.release(item, self.id))
                log.warning("forced stop: job %s put back on the queue", item)
                self.counted("released")
            except (RedisError, LostJob) as e:
                log.warning("forced stop: job %s left for the heartbeat check: %r", item, e)
            raise

    async def answer_job(self, item: str, stop: asyncio.Event | None) -> None:
        record = await self.store.start(item, self.id)
        if record is None or record["status"] in FINISHED:
            await self.store.drop(item, self.id)  # expired, or finished before a takeover
            return
        job_id, total = record["job_id"], record["total"]
        if record["caller"] not in self.services.config.api.keys:
            message = "The job's API key is no longer configured."
            await self.store.finish(item, self.id, FAILED, error_of("unknown_key", message))
            self.counted(FAILED)
            return
        caller = Caller(record["caller"], list(record["groups"]))
        quota = quota_for(self.services, self.store.redis, caller)
        answered = {r["index"] for r in record["results"]}
        log.info(
            "job %s of %s: attempt %d, %d/%d done",
            job_id,
            caller.name,
            record["attempts"],
            len(answered),
            total,
        )
        done = len(answered)
        for index, question in enumerate(record["questions"]):
            if index in answered:
                continue
            if stop is not None and stop.is_set():
                await self.store.release(item, self.id)
                log.info("stopping: job %s put back on the queue at %d/%d", job_id, done, total)
                self.counted("released")
                return
            try:
                await quota.admit(n=0)  # the budgets only; the rate slots were taken at submit
            except ApiError as e:
                await self.store.finish(item, self.id, FAILED, error_of(e.code, e.message))
                log.warning("job %s failed at %d/%d: %s", job_id, done, total, e.code)
                self.counted(FAILED)
                if self.metrics is not None:
                    self.metrics.api_error(e.code)
                return
            result = await self.answer(caller, quota, index, question, record["limits"])
            await self.store.add_result(item, self.id, result)
            done += 1
            log.info(
                "job %s: %d/%d (%s, trace %s)",
                job_id,
                done,
                total,
                result["status"],
                result["trace_id"],
            )
        await self.store.finish(item, self.id, DONE)
        log.info("job %s done", job_id)
        self.counted(DONE)

    async def answer(
        self, caller: Caller, quota: Quota, index: int, question: str, limits: dict | None
    ) -> dict:
        """One question's result: the answer, or the error `/v1/ask` would have given. It runs
        under its own tracer, as an API request does (S4-16), and its finished trace is counted
        in the worker's metrics (S4-17)."""
        trace_id = uuid4().hex
        result = {"index": index, "question": question, "trace_id": trace_id}
        try:
            body = AskRequest(question=question, limits=limits)
            with request_trace(trace_id, on_finish=self.observe):
                answer, _ = await answer_question(
                    self.services,
                    caller,
                    body,
                    trace_id,
                    time.perf_counter(),
                    quota,
                    self.services.client,
                    self.services.retriever,
                    self.store.redis,
                    self.connect,
                )
        except ApiError as e:
            if self.metrics is not None:
                self.metrics.api_error(e.code)
            return result | {"status": "error", "error": error_of(e.code, e.message, e.details)}
        except RedisError:
            raise
        except Exception:
            log.exception("a job question failed, trace_id=%s", trace_id)
            return result | {
                "status": "error",
                "error": error_of("internal_error", INTERNAL_MESSAGE),
            }
        return result | {"status": "answered", "answer": answer.model_dump()}


async def serve(config: Config, stop: asyncio.Event) -> None:
    """Open what the API's lifespan opens, then run one worker until stop is set."""
    services = Services(config, KeyRing({}), metrics=Metrics(models=model_slugs(config)))
    services.metrics.init_series(config, ["job"])
    serve_metrics(config, services.metrics)
    async with AsyncExitStack() as stack:
        services.client, services.fallback = await open_model_clients(
            stack, config, services.metrics
        )
        services.retriever = await asyncio.to_thread(
            stack.enter_context, open_retriever(config, url=index_url(config))
        )
        services.index_build = await asyncio.to_thread(index_build_id, config)
        # a socket timeout above the blocking wait on the queue
        services.redis = open_redis(config, socket_timeout=config.jobs.poll_s + 5)
        stack.push_async_callback(services.redis.aclose)
        services.ready = True
        await Worker(services).run(stop)


METRICS_HOST_ENV = "METRICS_HOST"


def serve_metrics(config: Config, metrics: Metrics) -> None:
    """Serve the worker's registry for Prometheus on a daemon thread (S4-17); port 0: none."""
    settings = config.metrics
    if settings.worker_port == 0:
        return
    host = os.environ.get(METRICS_HOST_ENV) or settings.worker_host
    start_http_server(settings.worker_port, addr=host, registry=metrics.registry)
    log.info("worker metrics on http://%s:%d/metrics", host, settings.worker_port)


async def amain(config: Config) -> None:
    stop = asyncio.Event()
    task = asyncio.current_task()

    def on_signal() -> None:
        if stop.is_set():
            log.warning("second signal: stopping now")
            task.cancel()
        else:
            log.info("stopping after the current question (send the signal again to stop now)")
            stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)
    try:
        await serve(config, stop)
    except asyncio.CancelledError:
        if not stop.is_set():
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Answer the background jobs queued with POST /v1/jobs (S4-10)."
    )
    parser.parse_args(argv)
    configure_logging()  # JSON lines with the trace ID (S4-16, logging.json)
    load_env()
    config = service_config(load_config())
    try:
        asyncio.run(amain(config))
    except IndexNotReady as e:
        print(f"worker: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:
        if "already accessed" in str(e):
            print(
                "worker: the search index is open in another process (`make serve`?). Until "
                "S4-11 adds the Qdrant server, stop it first: the API and the worker run in turns.",
                file=sys.stderr,
            )
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())

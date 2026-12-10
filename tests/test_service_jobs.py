"""Background jobs (S4-10, decision 35): `POST /v1/jobs`, `GET /v1/jobs/{id}` and the worker.

No network and no process: the API runs in a TestClient with a scripted model, fakeredis and a
fake MCP server (tests/test_service.py). The worker (factory_docs.worker) is driven by hand, one
loop turn (`step`) at a time, on the same fakeredis. A worker that "dies" is one whose heartbeat
key is deleted while it holds a job, as Redis would expire it after `[jobs] heartbeat_ttl_s`.
"""

import asyncio
import dataclasses
import json

import fakeredis
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from factory_docs.config import Config
from factory_docs.models import ModelCallError
from factory_docs.service.app import job_response
from factory_docs.service.jobs import QUEUE, LostJob, alive_key, item_of, processing_key
from factory_docs.service.state import Keys
from factory_docs.worker import Worker
from tests.agent_helpers import ScriptedClient, text_turn
from tests.test_service import (
    CONFIG,
    DEMO,
    EHS,
    FakeConnection,
    assert_envelope,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
    trace_of,
)
from tests.test_service_cache import BUILD
from tests.test_service_quota import Clock, keys_with, spent_today


def answering(cost_usd: float = 0.001) -> ScriptedClient:
    return ScriptedClient([], forever=text_turn("An answer.", cost_usd=cost_usd))


def jobs_app(tmp_path, server=None, rpm=20, daily_usd=0.5, cache=False, **api):
    """An app on a fakeredis server of its own (a test may open a second, sync client on it)."""
    server = server or fakeredis.FakeServer()
    redis = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    # the API's own model (only /v1/ask calls it); the worker gets one of its own
    app = build(tmp_path, answering(), redis=redis, keys=keys_with(rpm, daily_usd), **api)
    app.state.services.clock = Clock()
    if cache:
        app.state.services.index_build = BUILD
    return app


def worker_for(app, client, worker_id: str = "w1") -> Worker:
    """A worker sharing the app's config, clock, index build and Redis, with its own model."""
    services = dataclasses.replace(
        app.state.services, client=client, retriever=None, redis=app.state.redis
    )
    return Worker(services, FakeConnection, worker_id)


def submit(http, questions, headers=DEMO, **extra):
    return http.post("/v1/jobs", json={"questions": questions, **extra}, headers=headers)


def job_id_of(response) -> str:
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def run(coro):
    return asyncio.run(coro)


def queue(app) -> list[str]:
    return run(app.state.redis.lrange(QUEUE, 0, -1))


def held(app, worker_id: str) -> list[str]:
    return run(app.state.redis.lrange(processing_key(worker_id), 0, -1))


def die_holding(app, worker: Worker) -> str:
    """The worker takes the next queued job, starts it and dies (its heartbeat expires)."""
    store = worker.store
    run(store.beat(worker.id))
    run(store.reap(worker.id))
    item = run(store.claim(worker.id, 0.1))
    assert item is not None
    run(store.start(item, worker.id))
    run(app.state.redis.delete(alive_key(worker.id)))
    return item


# the happy path


def test_a_job_is_queued_then_answered_by_a_worker(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    response = submit(http, ["What is the flash point of RM 110?", "Hi"])
    job_id = job_id_of(response)
    body = response.json()
    assert body == {
        "job_id": job_id,
        "status": "queued",
        "total": 2,
        "status_url": f"/v1/jobs/{job_id}",
    }
    assert response.headers["Location"] == f"/v1/jobs/{job_id}"
    queued = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert queued["status"] == "queued" and queued["progress"] == "0/2"
    assert queued["attempts"] == 0 and queued["results"] == []

    client = answering()
    assert run(worker_for(app, client).step(timeout_s=0.1)) == item_of("demo", job_id)

    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "done" and job["progress"] == "2/2" and job["attempts"] == 1
    assert job["error"] is None and job["finished_at"] is not None
    assert job["cost_usd"] == pytest.approx(0.002)
    assert [r["question"] for r in job["results"]] == ["What is the flash point of RM 110?", "Hi"]
    for result in job["results"]:
        assert result["status"] == "answered" and result["error"] is None
        assert result["answer"]["answer"] == "An answer."
        assert result["answer"]["trace_id"] == result["trace_id"]
        trace = trace_of(tmp_path, result["trace_id"])
        assert trace["question"] == result["question"] and trace["caller"] == "demo"
    assert len(client.seen) == 2
    assert queue(app) == [] and held(app, "w1") == []


def test_the_key_groups_of_the_submission_reach_the_agent(tmp_path):
    app = jobs_app(tmp_path)
    job_id_of(submit(TestClient(app), ["Hi"], headers=EHS))
    run(worker_for(app, answering()).step(timeout_s=0.1))
    assert FakeConnection.started == [["public", "ehs"]]


def test_jobs_are_answered_oldest_first(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    first, second = (job_id_of(submit(http, [q])) for q in ("first", "second"))
    worker = worker_for(app, answering())
    assert run(worker.step(timeout_s=0.1)) == item_of("demo", first)
    assert run(worker.step(timeout_s=0.1)) == item_of("demo", second)


def test_an_empty_queue_returns_after_the_wait(tmp_path):
    app = jobs_app(tmp_path)
    assert run(worker_for(app, answering()).step(timeout_s=0.1)) is None


def test_the_status_shows_the_progress_while_the_job_runs(tmp_path):
    server = fakeredis.FakeServer()
    app = jobs_app(tmp_path, server)
    job_id = job_id_of(submit(TestClient(app), ["one", "two", "three"]))
    sync = fakeredis.FakeRedis(server=server, decode_responses=True)
    seen = []

    def turn(n):
        record = json.loads(sync.get(Keys("demo").job(job_id)))
        response = job_response(record)
        seen.append((response.status, response.progress))
        return text_turn("An answer.", cost_usd=0.001)

    run(worker_for(app, ScriptedClient([], forever=turn)).step(timeout_s=0.1))
    assert seen == [("running", "0/3"), ("running", "1/3"), ("running", "2/3")]


def test_a_finished_job_expires(tmp_path):
    app = jobs_app(tmp_path)
    job_id = job_id_of(submit(TestClient(app), ["Hi"]))
    key = Keys("demo").job(job_id)
    assert run(app.state.redis.ttl(key)) == -1  # a queued job waits as long as it takes
    run(worker_for(app, answering()).step(timeout_s=0.1))
    assert 0 < run(app.state.redis.ttl(key)) <= CONFIG.jobs.ttl_hours * 3600


# 404


def test_an_unknown_job_is_404(tmp_path):
    response = TestClient(jobs_app(tmp_path)).get("/v1/jobs/" + "0" * 32, headers=DEMO)
    body = assert_envelope(response, 404, "job_not_found")
    assert "this API key" in body["error"]["message"]


def test_another_keys_job_is_404(tmp_path):
    http = TestClient(jobs_app(tmp_path))
    job_id = job_id_of(submit(http, ["Hi"], headers=EHS))
    assert http.get(f"/v1/jobs/{job_id}", headers=EHS).status_code == 200
    assert_envelope(http.get(f"/v1/jobs/{job_id}", headers=DEMO), 404, "job_not_found")


def test_jobs_need_a_key(tmp_path):
    http = TestClient(jobs_app(tmp_path))
    assert_envelope(http.post("/v1/jobs", json={"questions": ["Hi"]}), 401, "unauthorized")
    assert_envelope(http.get("/v1/jobs/" + "0" * 32), 401, "unauthorized")


# a worker that dies


def test_a_dead_workers_job_is_requeued_once_and_then_answered(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id = job_id_of(submit(http, ["one", "two"]))
    item = die_holding(app, worker_for(app, answering(), "dead"))
    running = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert running["status"] == "running" and running["attempts"] == 1

    client = answering()
    assert run(worker_for(app, client, "w2").step(timeout_s=0.1)) == item
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "done" and job["progress"] == "2/2" and job["attempts"] == 2
    assert held(app, "dead") == [] and held(app, "w2") == [] and queue(app) == []
    assert "dead" not in run(app.state.redis.smembers("fd:_jobs:workers"))


def test_a_job_whose_worker_dies_twice_fails(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id = job_id_of(submit(http, ["one", "two"]))
    die_holding(app, worker_for(app, answering(), "first"))
    die_holding(app, worker_for(app, answering(), "second"))  # reaps "first", takes the job
    client = answering()
    assert run(worker_for(app, client, "third").step(timeout_s=0.1)) is None

    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "failed" and job["attempts"] == 2 and job["progress"] == "0/2"
    assert job["error"]["code"] == "worker_lost"
    assert "stopped 2 times" in job["error"]["message"]
    assert client.seen == [] and queue(app) == []
    assert held(app, "first") == held(app, "second") == held(app, "third") == []


def test_a_requeued_job_resumes_after_its_last_answer(tmp_path):
    class Killed(BaseException):
        """The worker process dies in the middle of the second question."""

    def dies_on_the_second_call(n):
        if n == 2:
            raise Killed
        return text_turn("An answer.", cost_usd=0.001)

    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id = job_id_of(submit(http, ["one", "two", "three"]))
    first = worker_for(app, ScriptedClient([], forever=dies_on_the_second_call), "first")
    with pytest.raises(Killed):
        run(first.step(timeout_s=0.1))
    run(app.state.redis.delete(alive_key("first")))
    assert http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()["progress"] == "1/3"

    client = answering()
    run(worker_for(app, client, "second").step(timeout_s=0.1))
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "done" and job["attempts"] == 2
    assert [r["index"] for r in job["results"]] == [0, 1, 2]
    assert len(client.seen) == 2  # "one" was not paid for again
    assert spent_today(app) == pytest.approx(0.003)


def test_a_worker_taken_for_dead_cannot_write_into_the_job_after_a_takeover(tmp_path):
    app = jobs_app(tmp_path)
    job_id_of(submit(TestClient(app), ["one"]))
    slow = worker_for(app, answering(), "slow")
    item = die_holding(app, slow)  # it was only slow, but its heartbeat expired
    other = worker_for(app, answering(), "other")
    run(other.store.beat(other.id))
    assert run(other.store.reap(other.id)) == [(item, "requeued")]
    run(other.store.start(run(other.store.claim(other.id, 0.1)), other.id))
    result = {"index": 0, "question": "one", "trace_id": "0" * 32, "status": "error"}
    with pytest.raises(LostJob):
        run(slow.store.add_result(item, "slow", result))
    with pytest.raises(LostJob):
        run(slow.store.finish(item, "slow", "done"))


# a worker that stops on purpose


def test_a_stopped_worker_puts_the_job_back_without_counting_the_attempt(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id = job_id_of(submit(http, ["one", "two"]))
    stop = asyncio.Event()

    def stop_during_the_first(n):
        stop.set()  # SIGTERM while the first question runs: it is finished first
        return text_turn("An answer.", cost_usd=0.001)

    worker = worker_for(app, ScriptedClient([], forever=stop_during_the_first))
    run(worker.step(stop, timeout_s=0.1))
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "queued" and job["progress"] == "1/2" and job["attempts"] == 0
    assert queue(app) == [item_of("demo", job_id)] and held(app, "w1") == []

    client = answering()
    run(worker_for(app, client, "w2").step(timeout_s=0.1))
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "done" and job["attempts"] == 1 and len(client.seen) == 1


def test_a_released_job_goes_to_the_head_of_the_queue(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    first = job_id_of(submit(http, ["one"]))
    second = job_id_of(submit(http, ["two"]))
    stop = asyncio.Event()
    stop.set()
    run(worker_for(app, answering()).step(stop, timeout_s=0.1))  # takes "first", puts it back
    assert run(worker_for(app, answering()).step(timeout_s=0.1)) == item_of("demo", first)
    assert queue(app) == [item_of("demo", second)]


def test_a_forced_stop_puts_the_job_back(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id = job_id_of(submit(http, ["one"]))
    slow = ScriptedClient([], forever=text_turn("An answer."), delay_s=5)

    async def cancel_soon():
        task = asyncio.create_task(worker_for(app, slow).step(timeout_s=0.1))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(cancel_soon())
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "queued" and job["attempts"] == 0 and job["progress"] == "0/1"
    assert queue(app) == [item_of("demo", job_id)] and held(app, "w1") == []


def test_a_worker_that_leaves_unregisters(tmp_path):
    app = jobs_app(tmp_path)
    stop = asyncio.Event()
    stop.set()
    worker = worker_for(app, answering())
    run(worker.run(stop))
    assert run(app.state.redis.smembers("fd:_jobs:workers")) == set()
    assert run(app.state.redis.exists(alive_key("w1"))) == 0


# limits and checks


def test_a_job_takes_one_rate_slot_per_question(tmp_path):
    http = TestClient(jobs_app(tmp_path, rpm=3))
    job_id_of(submit(http, ["one", "two", "three"]))
    response = http.post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
    assert_envelope(response, 429, "rate_limited")
    assert_envelope(submit(http, ["four"]), 429, "rate_limited")


def test_a_job_larger_than_the_free_slots_is_429(tmp_path):
    app = jobs_app(tmp_path, rpm=3)
    http = TestClient(app)
    assert_envelope(submit(http, ["one", "two", "three", "four"]), 429, "rate_limited")
    assert queue(app) == []


def test_a_too_long_question_is_422_and_takes_no_slot(tmp_path):
    app = jobs_app(tmp_path, rpm=1)
    http = TestClient(app)
    long = "x" * (CONFIG.api.max_question_chars + 1)
    body = assert_envelope(submit(http, ["fine", long]), 422, "invalid_request")
    assert body["error"]["details"][0]["loc"] == ["body", "questions", 1]
    assert queue(app) == []
    job_id_of(submit(http, ["fine"]))


def test_more_than_max_questions_is_422(tmp_path):
    http = TestClient(jobs_app(tmp_path))
    most = CONFIG.jobs.max_questions
    body = assert_envelope(submit(http, ["q"] * (most + 1)), 422, "invalid_request")
    assert f"at most {most} questions" in body["error"]["message"]


@pytest.mark.parametrize(
    "payload",
    [{"questions": []}, {"questions": ["  "]}, {"questions": "Hi"}, {"questions": ["Hi"], "x": 1}],
    ids=["empty", "blank", "not-a-list", "unknown-field"],
)
def test_a_bad_job_body_is_422(tmp_path, payload):
    http = TestClient(jobs_app(tmp_path))
    assert_envelope(http.post("/v1/jobs", json=payload, headers=DEMO), 422, "invalid_request")


def test_job_limits_above_the_servers_are_422_and_lower_ones_reach_every_question(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    above = {"max_steps": CONFIG.agent.max_steps + 1}
    assert_envelope(submit(http, ["Hi"], limits=above), 422, "invalid_request")
    job_id = job_id_of(submit(http, ["one", "two"], limits={"max_steps": 2}))
    run(worker_for(app, answering()).step(timeout_s=0.1))
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    for result in job["results"]:
        assert trace_of(tmp_path, result["trace_id"])["limits"]["max_steps"] == 2


def test_a_daily_budget_that_runs_out_midway_fails_the_job(tmp_path):
    app = jobs_app(tmp_path, daily_usd=0.0015)
    http = TestClient(app)
    job_id = job_id_of(submit(http, ["one", "two", "three"]))
    client = answering(0.001)
    run(worker_for(app, client).step(timeout_s=0.1))
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "failed" and job["progress"] == "2/3"
    assert job["error"]["code"] == "daily_budget_exhausted"
    assert len(client.seen) == 2
    assert spent_today(app) == pytest.approx(0.002)  # both answers were charged
    assert held(app, "w1") == []


def test_job_answers_count_against_the_guard(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id_of(submit(http, ["one", "two"]))
    run(worker_for(app, answering(0.001)).step(timeout_s=0.1))
    total = float(run(app.state.redis.get("fd:_guard:spent_usd")))
    assert total == pytest.approx(0.002)


# the cache and errors


def test_a_repeated_question_is_a_cache_hit_at_no_cost(tmp_path):
    app = jobs_app(tmp_path, cache=True)
    http = TestClient(app)
    first = job_id_of(submit(http, ["What is the flash point of RM 110?"]))
    second = job_id_of(submit(http, ["what is the  flash point of RM 110?"]))
    client = answering(0.001)
    worker = worker_for(app, client)
    run(worker.step(timeout_s=0.1))
    run(worker.step(timeout_s=0.1))
    jobs = [http.get(f"/v1/jobs/{j}", headers=DEMO).json() for j in (first, second)]
    assert [j["cost_usd"] for j in jobs] == [pytest.approx(0.001), 0.0]
    assert jobs[1]["results"][0]["answer"]["model_calls"] == 0
    assert len(client.seen) == 1
    # the API's /v1/ask finds the job's answer in the cache too
    response = http.post(
        "/v1/ask", json={"question": "What is the flash point of RM 110?"}, headers=DEMO
    )
    assert response.headers["X-Cache"] == "hit"


def test_a_model_error_is_that_questions_result_and_the_job_goes_on(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id = job_id_of(submit(http, ["one", "two"]))
    client = ScriptedClient(
        [ModelCallError("HTTP 503 from upstream", 503, 3), text_turn("An answer.")]
    )
    run(worker_for(app, client).step(timeout_s=0.1))
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "done" and job["progress"] == "2/2"
    failed, answered = job["results"]
    assert failed["status"] == "error" and failed["answer"] is None
    assert failed["error"]["code"] == "model_unavailable"
    assert "upstream" not in json.dumps(failed)  # the provider's text stays in the trace
    assert trace_of(tmp_path, failed["trace_id"])["stop_reason"] == "model_error"
    assert answered["status"] == "answered"


def test_a_job_of_a_key_no_longer_configured_fails(tmp_path):
    app = jobs_app(tmp_path)
    http = TestClient(app)
    job_id = job_id_of(submit(http, ["one"]))
    worker = worker_for(app, answering())
    api = worker.services.config.api
    keys = {k: v for k, v in api.keys.items() if k != "demo"}
    config = worker.services.config.model_copy(
        update={"api": api.model_copy(update={"keys": keys})}
    )
    worker.services = dataclasses.replace(worker.services, config=config)
    run(worker.step(timeout_s=0.1))
    job = http.get(f"/v1/jobs/{job_id}", headers=DEMO).json()
    assert job["status"] == "failed" and job["error"]["code"] == "unknown_key"


# config


def test_a_full_job_must_fit_every_keys_rate_limit():
    jobs = CONFIG.jobs.model_dump() | {"max_questions": 21}  # the demo keys allow 20 a minute
    with pytest.raises(ValidationError, match="max_questions"):
        Config.model_validate(CONFIG.model_dump() | {"jobs": jobs})


def test_the_heartbeat_must_outlive_two_beats():
    jobs = CONFIG.jobs.model_dump() | {"heartbeat_s": 15, "heartbeat_ttl_s": 30}
    with pytest.raises(ValidationError, match="heartbeat_ttl_s"):
        Config.model_validate(CONFIG.model_dump() | {"jobs": jobs})

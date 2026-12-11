"""PII masking through the service (S4-12, decision 37) and service traces without chunk text
(decision 43).

A request carries a +380 phone, an ІПН and an email. The tests look everywhere the service
puts text: what the model receives, the trace files, the log records, every Redis key and value
(session, memory, cache, quota, actions, jobs), the feedback log and the outbox. Only the masks
may be there. No network: a scripted model, fakeredis, a fake MCP server and, for decision 43,
an in-memory index with the fake embedder of the index tests.
"""

import asyncio
import json
import logging
from itertools import islice

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from factory_docs.chunking import Chunk
from factory_docs.config import ROOT
from factory_docs.models import ToolCall
from factory_docs.retriever import Retriever
from factory_docs.service.app import get_retriever, mask_question, pii_block
from factory_docs.service.schemas import AskRequest
from factory_docs.service.state import Keys
from factory_docs.service.traces import without_chunk_text
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.index_helpers import HashEmbedder, make_chunk
from tests.index_helpers import build as build_index
from tests.test_service import (
    CONFIG,
    DEMO,
    KEYS,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
    trace_of,
)
from tests.test_service_jobs import jobs_app, run, submit, worker_for
from tests.test_service_stream import (
    STREAM,
    TICKET,
    HangsOnSecondCall,
    asgi_request,
    stream,
    terminal,
)

PHONE = "+380 67 123 45 67"
TAX_ID = "3124506783"  # a valid ІПН check digit
EMAIL = "test.user@example.com"
QUESTION = f"Open a review ticket for RM 110. My phone is {PHONE}, ІПН {TAX_ID}, email {EMAIL}."
MASKED = "Open a review ticket for RM 110. My phone is [PHONE_1], ІПН [TAX_ID_1], email [EMAIL_1]."
COUNTS = {"phone": 1, "tax_id": 1, "email": 1}
# every way the originals could show up: the phone in pieces and in one, the ІПН, the email
RAW = ("123 45 67", "671234567", TAX_ID, EMAIL, "example.com")
BUILD = "test-build"


def assert_clean(text: str, where: str) -> None:
    for raw in RAW:
        assert raw not in text, f"{raw!r} in {where}"


def files_text(tmp_path) -> str:
    """Every file the service wrote: traces, the feedback log and the outbox."""
    service = tmp_path / "service"
    return "\n".join(
        f"{p}: {p.read_text(encoding='utf-8')}" for p in sorted(service.rglob("*")) if p.is_file()
    )


def redis_text(redis) -> str:
    """Every key and value in the fake Redis, whatever its type."""

    async def dump() -> dict:
        out = {}
        for key in await redis.keys("*"):
            kind = await redis.type(key)
            if kind == "string":
                out[key] = await redis.get(key)
            elif kind == "list":
                out[key] = await redis.lrange(key, 0, -1)
            elif kind == "hash":
                out[key] = await redis.hgetall(key)
            elif kind == "set":
                out[key] = sorted(await redis.smembers(key))
            elif kind == "zset":
                out[key] = await redis.zrange(key, 0, -1, withscores=True)
            else:
                out[key] = f"<{kind}>"
        return out

    return json.dumps(asyncio.run(dump()), ensure_ascii=False)


def model_text(client: ScriptedClient) -> str:
    return json.dumps(client.seen, ensure_ascii=False)


# the whole path of one dialog turn


def test_only_masks_reach_the_model_the_trace_the_logs_redis_and_the_files(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    args = json.dumps({"product_name": "RM 110", "reason": "the user asked for a review"})
    client = ScriptedClient(
        [
            tool_turn(ToolCall("c1", "create_review_ticket", args)),
            text_turn("The ticket for RM 110 waits for your confirm."),
        ]
    )
    app = build(tmp_path, client)
    http = TestClient(app)
    response = http.post("/v1/ask", json={"question": QUESTION, "session_id": "s1"}, headers=DEMO)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["guardrails"]["pii_masked"] == COUNTS

    # the user confirms the ticket (the outbox is written) and corrects the answer
    action_id = body["pending_actions"][0]["action_id"]
    assert http.post(f"/v1/actions/{action_id}/confirm", headers=DEMO).status_code == 200
    correction = f"Send the result to {EMAIL} or call {PHONE}."
    feedback = http.post(
        "/v1/feedback",
        json={"session_id": "s1", "rating": "down", "correction": correction},
        headers=DEMO,
    )
    assert feedback.status_code == 200, feedback.text

    # before the model call
    assert_clean(model_text(client), "the model's messages")
    assert MASKED in model_text(client)
    # the trace
    trace = trace_of(tmp_path, body["trace_id"])
    assert trace["question"] == MASKED
    assert trace["pii"] == {"masked": COUNTS}
    # every file, every Redis value, every log record
    files = files_text(tmp_path)
    assert_clean(files, "the service files")
    assert (tmp_path / "service" / "outbox.jsonl").exists()
    assert "Send the result to [EMAIL_1] or call [PHONE_1]." in files  # the feedback log
    stored = redis_text(app.state.redis)
    assert_clean(stored, "Redis")
    assert MASKED in stored  # the session turn
    assert "[EMAIL_1]" in stored and Keys("demo").memory in stored  # the correction
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert_clean(logs, "the logs")
    assert "personal data masked in the question" in logs
    assert "personal data masked in the correction" in logs


def test_a_question_without_personal_data_reports_nothing_masked(tmp_path):
    client = ScriptedClient([text_turn("Hello.")])
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask", json={"question": "Flash point of CAS 7664-93-9, UN 1830?"}, headers=DEMO
    )
    body = response.json()
    assert body["guardrails"]["pii_masked"] == {}
    trace = trace_of(tmp_path, body["trace_id"])
    assert trace["question"] == "Flash point of CAS 7664-93-9, UN 1830?"
    assert trace["pii"] == {"masked": {}}


# the cache


def test_another_phone_is_a_cache_hit_with_only_masks_in_its_trace(tmp_path):
    """The model never saw the phone, so two questions that differ only in it share an entry."""
    client = ScriptedClient([], forever=text_turn("Flash point −17 °C.", cost_usd=0.001))
    app = build(tmp_path, client)
    app.state.services.index_build = BUILD
    http = TestClient(app)
    first = http.post("/v1/ask", json={"question": f"Flash point? Call {PHONE}"}, headers=DEMO)
    other = "Flash point? Call +380 50 765 43 21"
    second = http.post("/v1/ask", json={"question": other}, headers=DEMO)
    assert first.headers["X-Cache"] == "miss" and second.headers["X-Cache"] == "hit"
    assert len(client.seen) == 1
    assert first.json()["guardrails"]["pii_masked"] == {"phone": 1}
    assert second.json()["guardrails"]["pii_masked"] == {"phone": 1}
    hit = trace_of(tmp_path, second.json()["trace_id"])
    assert hit["kind"] == "agent_trace_cached"
    assert hit["question"] == "Flash point? Call [PHONE_1]"
    assert hit["pii"] == {"masked": {"phone": 1}}
    assert_clean(files_text(tmp_path), "the service files")
    assert_clean(redis_text(app.state.redis), "Redis")
    assert "765 43 21" not in files_text(tmp_path) + redis_text(app.state.redis)


# the stream


def test_a_streamed_answer_has_only_masks_in_its_events_and_trace(tmp_path):
    client = ScriptedClient([text_turn("I can look that up.")])
    app = build(tmp_path, client)
    response, events = stream(app, QUESTION)
    assert response.status_code == 200
    kind, done = terminal(events)
    assert kind == "done" and done["guardrails"]["pii_masked"] == COUNTS
    assert_clean(response.text, "the stream")
    assert_clean(model_text(client), "the model's messages")
    assert trace_of(tmp_path, done["trace_id"])["question"] == MASKED
    assert_clean(files_text(tmp_path), "the service files")


@pytest.mark.anyio
async def test_a_cancelled_streams_trace_has_only_masks(tmp_path):
    client = HangsOnSecondCall(tool_turn(TICKET, cost_usd=0.002))
    app = build(tmp_path, client)
    body = json.dumps({"question": QUESTION}).encode()
    sent: list[dict] = []
    tool_sent = asyncio.Event()
    asked = 0

    async def receive():
        nonlocal asked
        asked += 1
        if asked == 1:
            return {"type": "http.request", "body": body, "more_body": False}
        await tool_sent.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and b"event: tool" in message.get("body", b""):
            tool_sent.set()

    await asyncio.wait_for(app(asgi_request(STREAM, body, KEYS["demo"]), receive, send), 10)
    start = next(m for m in sent if m["type"] == "http.response.start")
    trace = trace_of(tmp_path, dict(start["headers"])[b"x-trace-id"].decode())
    assert trace["kind"] == "agent_trace_stopped"
    assert trace["question"] == MASKED and trace["pii"] == {"masked": COUNTS}
    assert_clean(files_text(tmp_path), "the service files")


# jobs


def test_a_jobs_questions_are_masked_before_they_reach_redis(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    app = jobs_app(tmp_path)
    http = TestClient(app)
    response = submit(http, [QUESTION, "Hi"])
    assert response.status_code == 202
    assert_clean(redis_text(app.state.redis), "Redis after the submission")

    client = ScriptedClient([], forever=text_turn("An answer.", cost_usd=0.001))
    run(worker_for(app, client).step(timeout_s=0.1))
    job = http.get(f"/v1/jobs/{response.json()['job_id']}", headers=DEMO).json()
    assert job["status"] == "done"
    assert [r["question"] for r in job["results"]] == [MASKED, "Hi"]
    assert trace_of(tmp_path, job["results"][0]["trace_id"])["question"] == MASKED
    assert_clean(model_text(client), "the worker model's messages")
    assert_clean(redis_text(app.state.redis), "Redis after the job")
    assert_clean(files_text(tmp_path), "the service files")
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert_clean(logs, "the logs")
    assert "personal data masked in the job question 1" in logs


# helpers


def test_mask_question_keeps_the_rest_of_the_request():
    body = AskRequest(question=QUESTION, session_id="s1", limits={"max_steps": 3})
    masked, counts = mask_question(body, "t" * 32)
    assert masked.question == MASKED and counts == COUNTS
    assert masked.session_id == "s1" and masked.limits == body.limits
    assert pii_block(counts) == {"pii": {"masked": COUNTS}}
    assert pii_block(None) == {"pii": {"masked": {}}}


# decision 43: no chunk text in a service trace

CHUNK_ID = "D901-s-0001"
CHUNK_TEXT = "Solvent A flash point 23 °C closed cup, tested to ISO 2719."


@pytest.fixture
def index_client():
    with (ROOT / "data" / "chunks" / "chunks.jsonl").open(encoding="utf-8") as f:
        base = Chunk.model_validate_json(next(islice(f, 1)))
    fields = {"index": 0, "language": "en", "doc_type": "sds", "supersedes": None}
    chunks = [
        make_chunk(
            base, "D901-s-0000", "Solvent A. Section 1 identification.", doc_id="D901", **fields
        ),
        make_chunk(base, CHUNK_ID, CHUNK_TEXT, doc_id="D901", **(fields | {"index": 1})),
    ]
    client = QdrantClient(":memory:")
    build_index(client, "structure", chunks)
    yield client
    client.close()


def test_a_service_trace_keeps_chunk_ids_and_lengths_but_not_the_text(tmp_path, index_client):
    retriever = Retriever(CONFIG, index_client, "structure", HashEmbedder(), None)
    read = ToolCall("c1", "read_chunk", json.dumps({"chunk_id": CHUNK_ID}))
    cited = f'Flash point 23 °C [{CHUNK_ID} "flash point 23 °C closed cup"].'
    client = ScriptedClient(
        [
            tool_turn(read),
            text_turn(cited),
            text_turn(f'As I said: [{CHUNK_ID} "flash point 23 °C"].'),  # turn 2: no tool call
        ]
    )
    app = build(tmp_path, client)
    app.dependency_overrides[get_retriever] = lambda: retriever
    http = TestClient(app)
    first = http.post(
        "/v1/ask", json={"question": "Flash point?", "session_id": "s1"}, headers=DEMO
    )
    assert first.status_code == 200, first.text
    assert first.json()["citations"] == "ok"
    # the model got the text...
    assert CHUNK_TEXT in model_text(client)
    # ...the saved trace has the ID and the length only
    trace = trace_of(tmp_path, first.json()["trace_id"])
    content = json.loads(trace["steps"][0]["tool_results"][0]["content"])
    shown = {c["chunk_id"]: c for c in content["chunks"]}  # the chunk and its neighbour
    assert shown[CHUNK_ID]["text_chars"] == len(CHUNK_TEXT)
    assert all("text" not in c and "text_chars" in c for c in shown.values())
    # the answer's own quote stays (it is the answer); the rest of the chunk is nowhere
    assert "ISO 2719" not in json.dumps(trace, ensure_ascii=False)
    # the session carries the cited text, so the next turn's citation check still passes
    assert "ISO 2719" in redis_text(app.state.redis)
    second = http.post("/v1/ask", json={"question": "Again?", "session_id": "s1"}, headers=DEMO)
    assert second.json()["citations"] == "ok"


def test_without_chunk_text_leaves_the_trace_in_memory_whole():
    hit = {"chunk_id": CHUNK_ID, "score": 0.9, "text": CHUNK_TEXT}
    trace = {
        "question": "q",
        "steps": [
            {
                "step": 1,
                "tool_results": [
                    {"status": "ok", "content": json.dumps({"hits": [hit], "best_score": 0.9})},
                    {"status": "ok", "content": json.dumps({"records": [{"doc_id": "D003"}]})},
                    {"status": "tool_error", "content": "not json"},
                ],
            }
        ],
    }
    out = without_chunk_text(trace)
    results = out["steps"][0]["tool_results"]
    assert json.loads(results[0]["content"]) == {
        "hits": [{"chunk_id": CHUNK_ID, "score": 0.9, "text_chars": len(CHUNK_TEXT)}],
        "best_score": 0.9,
    }
    assert results[1:] == trace["steps"][0]["tool_results"][1:]  # registry records, errors
    assert json.loads(trace["steps"][0]["tool_results"][0]["content"])["hits"][0] == hit

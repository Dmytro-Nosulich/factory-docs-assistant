"""One request through every layer (S5-05): evals/walkthrough.py, with no stack and no network.

The stream client on a scripted SSE reply, the rule that the walkthrough opens with a cache
miss, the mapping of a trace to the 13 steps of the README diagram (a full request, a cache hit,
a fallback), the /metrics series a request moved, and the check that refuses a record holding
the raw personal data.
"""

import json

import httpx
import pytest

from evals.walkthrough import (
    NOT_RUN,
    STEPS,
    layer_steps,
    miss_first_problem,
    moved,
    moved_lines,
    pii_leaks,
    steps_table,
    stream_ask,
)


def sse(kind: str, data: dict) -> str:
    return f"event: {kind}\ndata: {json.dumps(data)}\n\n"


DONE = {
    "answer": 'Butyl rubber [D003-s-0015 "kauczuk"]',
    "citations": "ok",
    "trace_id": "t-main",
    "cost_usd": 0.002,
    "guardrails": {"pii_masked": {"email": 1}, "blocked": False, "citations": "ok"},
}


def client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(handler))


@pytest.mark.anyio
async def test_stream_ask_counts_events_and_keeps_the_done_payload_with_no_session():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        text = (
            sse("step", {"step": 1, "kind": "tool_step"})
            + sse("tool", {"step": 1, "name": "search_corpus", "status": "ok", "duration_s": 2.5})
            + sse("step", {"step": 2, "kind": "tool_step"})
            + sse("token", {"step": 2, "kind": "tool_step", "text": "Butyl"})
            + sse("token", {"step": 2, "kind": "tool_step", "text": " rubber"})
            + sse("done", DONE)
        )
        headers = {"X-Cache": "miss", "X-Trace-Id": "t-main"}
        return httpx.Response(200, text=text, headers=headers)

    async with client(handler) as http:
        record = await stream_ask(http, "Q?", 10.0)
    assert seen["body"] == {"question": "Q?"}  # no session_id: the cache applies
    assert record["status"] == "done" and record["x_cache"] == "miss"
    assert record["events"] == {"step": 2, "tool": 1, "token": 2, "done": 1}
    assert record["tools"] == [
        {"step": 1, "name": "search_corpus", "status": "ok", "duration_s": 2.5}
    ]
    assert record["done"] == DONE and record["trace_id"] == "t-main"
    client_times = record["client"]
    assert client_times["first_event_s"] <= client_times["first_token_s"] <= client_times["e2e_s"]


@pytest.mark.anyio
async def test_stream_ask_records_an_http_error_with_its_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"code": "rate_limited"}})

    async with client(handler) as http:
        record = await stream_ask(http, "Q?", 10.0)
    assert (record["status"], record["error_code"]) == ("http_error", "rate_limited")
    assert record["done"] is None


def test_the_walkthrough_must_open_with_a_cache_miss():
    assert miss_first_problem({"status": "done", "x_cache": "miss"}) is None
    assert "cached" in miss_first_problem({"status": "done", "x_cache": "hit"})
    assert "rate_limited" in miss_first_problem(
        {"status": "http_error", "error_code": "rate_limited"}
    )


def span(id, span_name, parent=None, /, duration=0.01, outcome="ok", **attrs):
    return {
        "id": id,
        "parent": parent,
        "name": span_name,
        "start_s": 0.0,
        "duration_s": duration,
        "status": outcome,
        "attrs": attrs,
    }


def full_trace(fallback: bool = False) -> dict:
    attempts = [span(9, "model.attempt", 8, model="haiku-5.5", role="primary")]
    if fallback:
        attempts = [
            span(9, "model.attempt", 8, outcome="error", model="haiku-5.5", role="primary",
                 error="ModelCallError", error_status=503),
            span(10, "model.attempt", 8, model="gpt-6-luna", role="fallback"),
        ]  # fmt: skip
    return {
        "trace_id": "t-main",
        "caller": "demo",
        "caller_groups": ["public"],
        "citations": {
            "status": "ok",
            "first": {"chunks": ["D003-s-0015"], "records": [], "errors": []},
            "final": None,
        },
        "guardrails": {"output": {"blocked": False, "reasons": []}},
        "spans": [
            span(1, "pii.mask", masked=1, kinds={"email": 1}),
            span(2, "quota.admit", n=1),
            span(3, "guardrails.input", blocked=False),
            span(4, "cache.lookup", status="miss"),
            span(5, "memory.load"),
            span(6, "mcp.start", duration=0.36),
            span(7, "agent", duration=8.0),
            span(8, "model.call", 7, prompt_tokens=6000, completion_tokens=100, cost_usd=0.0007),
            *attempts,
            span(11, "tool", 7, duration=4.6, name="search_corpus", status="ok"),
            span(12, "search.rerank", 11, duration=4.5, candidates=15),
            span(13, "citations.check", 7),
            span(14, "guardrails.output"),
            span(15, "trace.save"),
            span(16, "quota.charge"),
            span(17, "cache.store", stored=not fallback),
        ],
    }


def test_layer_steps_names_every_step_of_a_full_request():
    steps = layer_steps(full_trace())
    assert [s["step"] for s in steps] == list(range(1, 14)) == [n for n, _, _ in STEPS]
    by = {s["step"]: s["this_run"] for s in steps}
    assert by[1] == "key `demo`, access groups: public"
    assert by[2] == "1 value(s) masked (email 1)"
    assert by[4] == "passed (no attack rule matched)"
    assert by[5] == "miss"
    assert by[6].startswith(NOT_RUN)  # no session
    assert by[8] == "1: search_corpus ok 4.60 s (rerank 4.50 s)"
    assert by[9] == "1 call(s), 6100 tokens, $0.00070; attempts: haiku-5.5 (primary) ok x1"
    assert by[3] == "admitted in 10.0 ms"  # under 0.1 s in milliseconds
    assert by[7] == "memory loaded in 10.0 ms; MCP server started in 0.36 s"
    assert by[10] == "`ok`: cites D003-s-0015"
    assert by[12] == "cost charged to the key and the guard; stored in the cache"
    assert by[13] == "saved as `t-main`"
    table = steps_table(steps)
    assert table[2] == "| 1 | API key | key `demo`, access groups: public |"
    assert len(table) == 2 + 13


def test_layer_steps_shows_the_failed_primary_and_the_fallback():
    by = {s["step"]: s["this_run"] for s in layer_steps(full_trace(fallback=True))}
    assert "haiku-5.5 (primary) 503 x1" in by[9]
    assert "gpt-6-luna (fallback) ok x1" in by[9]
    assert by[12].endswith("not stored in the cache")


def test_layer_steps_of_a_cache_hit_say_what_did_not_run():
    trace = {
        "trace_id": "t-hit",
        "caller": "demo",
        "caller_groups": ["public"],
        "cache": {"status": "hit", "source_trace_id": "t-main"},
        "spans": [
            span(1, "pii.mask", masked=1, kinds={"email": 1}),
            span(2, "quota.admit", n=1),
            span(3, "guardrails.input", blocked=False),
            span(4, "cache.lookup", status="hit"),
        ],
    }
    by = {s["step"]: s["this_run"] for s in layer_steps(trace)}
    assert by[5] == "hit, the answer of trace `t-main`"
    for step in (7, 8, 9, 10, 11, 12):
        assert by[step] == NOT_RUN, step
    assert by[13] == "saved as `t-hit` (this path writes it with no span)"


METRICS_BEFORE = """\
# TYPE fd_answers_total counter
fd_answers_total{endpoint="stream",key="demo",outcome="answered"} 2.0
# TYPE fd_http_requests_total counter
fd_http_requests_total{method="GET",route="/metrics",status="200",key=""} 5.0
# TYPE fd_guard_spent_usd gauge
fd_guard_spent_usd 0.5
# TYPE fd_answer_duration_seconds histogram
fd_answer_duration_seconds_bucket{endpoint="stream",cache="miss",le="10.0"} 1.0
fd_answer_duration_seconds_bucket{endpoint="stream",cache="miss",le="+Inf"} 1.0
fd_answer_duration_seconds_count{endpoint="stream",cache="miss"} 1.0
fd_answer_duration_seconds_sum{endpoint="stream",cache="miss"} 8.0
"""

METRICS_AFTER = """\
# TYPE fd_answers_total counter
fd_answers_total{endpoint="stream",key="demo",outcome="answered"} 3.0
# TYPE fd_http_requests_total counter
fd_http_requests_total{method="GET",route="/metrics",status="200",key=""} 9.0
# TYPE fd_guard_spent_usd gauge
fd_guard_spent_usd 0.5025
# TYPE fd_answer_duration_seconds histogram
fd_answer_duration_seconds_bucket{endpoint="stream",cache="miss",le="10.0"} 2.0
fd_answer_duration_seconds_bucket{endpoint="stream",cache="miss",le="+Inf"} 2.0
fd_answer_duration_seconds_count{endpoint="stream",cache="miss"} 2.0
fd_answer_duration_seconds_sum{endpoint="stream",cache="miss"} 17.5
"""


def test_moved_keeps_the_changed_series_without_buckets_or_scrapes():
    rows = moved(METRICS_BEFORE, METRICS_AFTER)
    assert moved_lines(rows) == [
        'fd_answer_duration_seconds_count{cache="miss",endpoint="stream"} +1',
        'fd_answer_duration_seconds_sum{cache="miss",endpoint="stream"} +9.5',
        'fd_answers_total{endpoint="stream",key="demo",outcome="answered"} +1',
        "fd_guard_spent_usd 0.5 -> 0.5025",
    ]
    assert moved(METRICS_AFTER, METRICS_AFTER) == []


def test_pii_leaks_finds_the_raw_value_and_only_it():
    record = [
        {"trace": {"question": "send to [EMAIL_1]"}},
        {"answer": "ok", "notes": ["a@b.example"]},
    ]
    assert pii_leaks(record, "shift@example.com") == []
    record[1]["notes"].append("write to shift@example.com")
    assert pii_leaks(record, "shift@example.com") == ["$[1].notes[1]"]

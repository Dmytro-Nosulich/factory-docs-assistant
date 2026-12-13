"""The benchmark (S4-20; evals/bench.py, scripts/bench.py). No network: the client runs against
the real app through httpx's ASGI transport, with a scripted model, a real in-memory retriever
(S4-16's fixture), a fake MCP server and fakeredis."""

import asyncio
import importlib.util
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from evals import bench_run
from evals.bench import (
    AGENT_CODE,
    BENCH_END,
    BENCH_START,
    COST_END,
    COST_START,
    GUARDRAILS,
    LOCK_WAIT,
    MCP,
    MODEL,
    OTHER,
    RERANK,
    SEARCH,
    STAGE_GROUPS,
    TOOLS,
    UNACCOUNTED,
    BenchError,
    BenchQuery,
    adds_up,
    answer_ttft,
    bench_section,
    corpus_calls,
    cost,
    cost_section,
    latency,
    load_bench_queries,
    parse_sse,
    run_phases,
    stage_seconds,
    stages,
    summarize,
)
from factory_docs.config import ROOT, load_config
from factory_docs.retrieval_eval import replace_section
from factory_docs.service.streaming import sse
from factory_docs.test_set import load_test_set
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.test_service import (
    DEMO,
    KEYS,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
)
from tests.test_service_quota import Clock
from tests.test_service_tracing import (  # noqa: F401 - retriever is a fixture
    ANSWER,
    QUESTION,
    no_gc_pause,
    retriever,
    traced_app,
)
from tests.test_service_tracing import (
    SEARCH as SEARCH_CALL,
)

spec = importlib.util.spec_from_file_location("bench_script", ROOT / "scripts" / "bench.py")
bench_script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench_script)


# the questions


def test_the_bench_questions_are_the_24_test_set_questions_in_order():
    queries = load_bench_queries()
    assert [q.id for q in queries] == [f"T{n:02d}" for n in range(1, 25)]
    by_id = {q.id: q for q in load_test_set()}
    for q in queries:  # read from the test set, not copied
        assert (q.question, q.language, q.category) == (
            by_id[q.id].question,
            by_id[q.id].language,
            by_id[q.id].category.value,
        )
    assert len({q.language for q in queries}) == 9


@pytest.mark.parametrize(
    "text, problem",
    [
        ('ids = ["T01", "T01"]', "repeated IDs T01"),
        ('ids = ["T01", "T99"]', "not in the test set: T99"),
        ('ids = ["T01"]\nnote = "x"', "must hold only `ids`"),
        ("ids = [1]", "every ID must be a string"),
        ('ids = ["T01", "T02"]', "2 questions, at least 20 needed"),
        ("ids = [", "not valid TOML"),
    ],
)
def test_a_bad_question_file_is_refused(tmp_path, text, problem):
    path = tmp_path / "bench.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(BenchError, match=re.escape(problem)):
        load_bench_queries(path)


# the stages


def span(id_, span_name, duration, parent=None, start=0.0, **attrs):
    return {
        "id": id_,
        "parent": parent,
        "name": span_name,
        "start_s": start,
        "duration_s": duration,
        "status": "ok",
        "attrs": attrs,
    }


def hand_trace() -> dict:
    """One request, counted by hand: 10.303 s end to end."""
    spans = [
        span(1, "pii.mask", 0.001),
        span(2, "mcp.start", 0.3),
        span(3, "agent", 10.0),
        span(4, "model.call", 2.0, 3, prompt_tokens=1000, completion_tokens=100, ttft_s=0.4),
        span(5, "model.attempt", 1.99, 4),
        span(6, "tool", 6.0, 3),
        span(7, "search.lock_wait", 0.5, 6),
        span(8, "search.embed", 0.01, 6),
        span(9, "search.rerank", 5.0, 6),
        span(10, "guardrails.documents", 0.004, 6),
        span(11, "citations.check", 0.001, 3),
    ]
    return {"timing": {"e2e_s": 10.303, "unaccounted_s": 0.002}, "stages": {}, "spans": spans}


def test_the_stage_groups_are_the_spans_own_time_and_add_up_to_e2e():
    groups, unknown = stage_seconds(hand_trace())
    expected = {
        GUARDRAILS: 0.001 + 0.004,
        MCP: 0.3,
        AGENT_CODE: (10.0 - 2.0 - 6.0 - 0.001) + 0.001,
        MODEL: (2.0 - 1.99) + 1.99,  # the attempt nests in the call: counted once
        TOOLS: 6.0 - 0.5 - 0.01 - 5.0 - 0.004,  # the search inside the tool: counted once
        LOCK_WAIT: 0.5,
        SEARCH: 0.01,
        RERANK: 5.0,
        UNACCOUNTED: 0.002,
    }
    assert groups == pytest.approx(expected)
    assert unknown == []
    assert sum(groups.values()) == pytest.approx(10.303)
    assert adds_up(hand_trace())


def test_an_unknown_span_is_counted_as_other_and_an_open_one_stays_in_its_parent():
    trace = hand_trace()
    trace["spans"].append(span(12, "new.stage", 0.2, 3))
    trace["spans"].append(span(13, "tool", None, 3))  # left running after its timeout
    groups, unknown = stage_seconds(trace)
    assert unknown == ["new.stage"]
    assert groups[OTHER] == pytest.approx(0.2)
    assert groups[AGENT_CODE] == pytest.approx(10.0 - 2.0 - 6.0 - 0.001 - 0.2 + 0.001)
    assert sum(groups.values()) == pytest.approx(10.303)


def test_a_trace_whose_stages_do_not_add_up_is_caught():
    trace = hand_trace()
    trace["timing"]["e2e_s"] = 11.0  # 0.7 s that no span and no unaccounted time explain
    assert not adds_up(trace)


def test_every_span_the_code_opens_has_a_stage_group():
    """A new span must get a group here, or the breakdown would show it as `other spans`; a
    group for a span that no longer exists is stale. Spans are opened as span("name", ...)."""
    pattern = re.compile(r"""\bspan\(\s*"([a-z0-9_.]+)\"""")
    opened = set()
    for path in (ROOT / "src" / "factory_docs").rglob("*.py"):
        opened |= set(pattern.findall(path.read_text(encoding="utf-8")))
    assert "search.rerank" in opened and "model.attempt" in opened  # the scan finds them
    assert sorted(opened - set(STAGE_GROUPS)) == []
    assert sorted(set(STAGE_GROUPS) - opened) == []


# the stream


def test_parse_sse_reads_the_events_the_service_sends():
    text = sse("step", {"step": 1, "kind": "tool_step"}) + sse("token", {"text": "Flash 23 °C"})
    text += ": a comment\n\n" + sse("done", {"answer": "x", "cost_usd": 0.001})
    assert parse_sse(text) == [
        ("step", {"step": 1, "kind": "tool_step"}),
        ("token", {"text": "Flash 23 °C"}),
        ("done", {"answer": "x", "cost_usd": 0.001}),
    ]
    assert parse_sse(text.replace("\n", "\r\n")) == parse_sse(text)


def bench_queries(n: int) -> list[BenchQuery]:
    return [BenchQuery(f"T{i:02d}", QUESTION, "en", "answerable") for i in range(1, n + 1)]


def bench_over(app, queries, runs: int, concurrency: int, cold: bool = True) -> list[dict]:
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=DEMO
        ) as http:
            return await run_phases(http, queries, "t1", runs, concurrency, 30.0, 2.0, cold=cold)

    return asyncio.run(go())


def test_the_client_times_each_phase_and_reads_each_trace(tmp_path, retriever):  # noqa: F811
    turns = [tool_turn(SEARCH_CALL, cost_usd=0.0001), text_turn(ANSWER, cost_usd=0.0002)]
    app = traced_app(tmp_path, retriever, ScriptedClient(turns * 4))
    records = bench_over(app, bench_queries(2), runs=1, concurrency=1)

    assert [(r["phase"], r["run"], r["query_id"]) for r in records] == [
        ("cold", 1, "T01"),
        ("sequential", 1, "T01"),
        ("sequential", 1, "T02"),
        ("concurrent", 1, "T01"),
    ]
    assert len({r["session_id"] for r in records}) == 4  # a new session each
    for r in records:
        assert r["status"] == "done" and r["http_status"] == 200, r
        assert r["x_cache"] == "bypass"  # the session skips the cache
        assert r["answer"]["cost_usd"] == pytest.approx(0.0003)
        assert r["answer"]["citations"] == "ok" and r["answer"]["model_calls"] == 2
        client = r["client"]
        assert 0 <= client["first_event_s"] <= client["ttft_s"] <= client["e2e_s"]
        trace = r["trace"]
        assert trace is not None and adds_up(trace)
        assert {"model.call", "search.rerank", "session.lock_wait"} <= set(trace["stages"])
        assert "text" not in str(trace["spans"])  # spans hold numbers and names

    s = summarize(
        {
            "settings": {"runs": 1, "concurrency": 1},
            "prices": {"models": {}},
            "requests": records,
        }
    )
    assert s["latency"]["sequential"]["answered"] == 2
    assert s["stages"]["sequential"]["adds_up"] == 2
    assert s["stages"]["sequential"]["groups"][RERANK]["mean_s"] >= 0.10  # the slow reranker
    assert s["model"]["calls"] == 4


def test_a_failed_request_is_recorded_not_raised(tmp_path):
    """The demo key allows 20 requests a minute, so the 21st and 22nd are 429. The service's
    clock stands still, so the requests cannot straddle two windows."""
    app = build(tmp_path, ScriptedClient([], forever=text_turn("Hi.")))
    app.state.services.clock = Clock()
    records = bench_over(app, bench_queries(22), runs=1, concurrency=0, cold=False)
    statuses = [r["status"] for r in records]
    assert statuses[:20] == ["done"] * 20
    assert statuses[20:] == ["http_error", "http_error"]
    assert [r["error_code"] for r in records[20:]] == ["rate_limited", "rate_limited"]
    assert latency(records)["answered"] == 20 and latency(records)["requests"] == 22


# the summaries, counted by hand


PRICES = {
    "haiku-5.5": {
        "slug": "anthropic/claude-haiku-5.5",
        "listed_in": 0.10,
        "listed_out": 0.50,
        "config_in": 0.10,
        "config_out": 0.50,
        "config_checked": "2026-10-21",
    }
}


def record(phase, run, qid, e2e, ttft, cost_usd, prompt, completion, rerank, status="done"):
    trace = {
        "timing": {"e2e_s": e2e, "spans_s": e2e, "unaccounted_s": 0.0},
        "stages": {"search.rerank": {"count": 1, "total_s": rerank}},
        "spans": [
            span(1, "agent", e2e - rerank),
            span(
                2,
                "model.call",
                e2e - rerank - 0.5,
                1,
                model="anthropic/claude-haiku-5.5-20261101",
                prompt_tokens=prompt,
                completion_tokens=completion,
                ttft_s=0.3,
                latency_s=1.0,
            ),
            span(3, "search.rerank", rerank),
        ],
    }
    out = {
        "phase": phase,
        "run": run,
        "query_id": qid,
        "language": "en",
        "category": "answerable",
        "status": status,
        "error_code": None if status == "done" else "timeout",
        "x_cache": "bypass",
        "client": {"e2e_s": e2e, "ttft_s": ttft, "first_event_s": 0.01},
        "trace": trace if status == "done" else None,
    }
    if status == "done":
        out["answer"] = {
            "cost_usd": cost_usd,
            "partial": False,
            "fallback": False,
            "degraded": False,
            "blocked": False,
            "citations": "ok",
        }
    return out


def fixture_run() -> dict:
    return {
        "kind": "bench_run",
        "created_at": "2026-12-13T12:00:00+00:00",
        "complete": True,
        "git": {"commit": "abcdef1234567"},
        "settings": {
            "target": "docker compose",
            "url": "http://127.0.0.1:8000",
            "queries": ["T01", "T02"],
            "runs": 2,
            "concurrency": 2,
            "cold_checked": True,
            "agent": {"model": "haiku-5.5", "prompt": "agent", "prompt_version": "v6"},
            "fallback_model": "gpt-6-luna",
            "search": {
                "embedding": "embeddinggemma",
                "reranker": "bge-m3-int8",
                "rerank_candidates": 30,
            },
            "environment": {"docker_ncpu": 8, "client_platform": "macOS"},
        },
        "prices": {"checked": "2026-12-13", "models": PRICES},
        "requests": [
            record("cold", 1, "T01", 20.0, 9.0, 0.002, 10_000, 200, 9.0),
            record("sequential", 1, "T01", 10.0, 5.0, 0.001, 6_000, 100, 4.0),
            record("sequential", 1, "T02", 12.0, 6.0, 0.003, 20_000, 300, 6.0),
            record("sequential", 2, "T01", 8.0, None, 0.002, 8_000, 200, 3.0),
            record("sequential", 2, "T02", 14.0, 7.0, 0.002, 12_000, 200, 5.0),
            record("concurrent", 1, "T01", 30.0, 25.0, 0.004, 9_000, 100, 4.0),
            record("concurrent", 1, "T02", 0.0, None, None, 0, 0, 0.0, status="timeout"),
        ],
    }


def test_latency_percentiles_are_nearest_rank_over_the_answered_requests():
    s = summarize(fixture_run())["latency"]
    seq = s["sequential"]
    assert (seq["requests"], seq["answered"], seq["ttft_n"]) == (4, 4, 3)
    assert (seq["e2e_p50"], seq["e2e_p95"], seq["e2e_p99"]) == (10.0, 14.0, 14.0)
    assert (seq["ttft_p50"], seq["ttft_p99"]) == (6.0, 7.0)  # one answer streamed no token
    assert s["runs"][1]["e2e_p50"] == 10.0 and s["runs"][2]["e2e_p50"] == 8.0
    assert s["cold"]["e2e_p50"] == 20.0
    # the answer token: the last model call's start (the agent span's start, 0) + its ttft_s
    assert seq["answer_ttft_n"] == 4 and seq["answer_ttft_p50"] == pytest.approx(0.3)
    assert (s["concurrent"]["requests"], s["concurrent"]["answered"]) == (2, 1)


def test_cost_per_1000_counts_the_cold_and_sequential_answers_by_hand():
    c = cost(fixture_run())
    assert c["n"] == 5
    # reported: (0.002 + 0.001 + 0.003 + 0.002 + 0.002) / 5 = 0.002 -> $2 per 1000
    assert c["per_1000_usd"] == pytest.approx(2.0)
    assert (c["reported_p50_usd"], c["reported_max_usd"]) == (0.002, 0.003)
    # tokens x price: 56,000 prompt x $0.10 + 1,000 completion x $0.50 per 1M, over 5 requests
    assert c["tokens"] == {"haiku-5.5": {"prompt": 56_000, "completion": 1_000}}
    assert c["priced_per_1000_usd"] == pytest.approx(1000 * (0.0056 + 0.0005) / 5)
    assert c["unpriced_calls"] == 0
    # rerank: (9 + 4 + 6 + 3 + 5) / 5 = 5.4 s per request -> 5400 s per 1000
    assert c["rerank_s_per_1000"] == pytest.approx(5400.0)
    assert c["bench_spent_usd"] == pytest.approx(0.014)  # the concurrent answer included


def test_the_answer_token_is_the_last_model_calls_first_token():
    trace = hand_trace()
    trace["spans"].append(span(12, "model.call", 1.0, 3, start=9.0, ttft_s=0.25))
    assert answer_ttft(trace) == pytest.approx(9.25)
    trace["spans"][-1]["attrs"]["ttft_s"] = None  # the last call streamed no token
    assert answer_ttft(trace) is None
    assert answer_ttft({"spans": []}) is None


def test_corpus_timeouts_and_searches_with_no_result_are_counted():
    """Two requests: one whose two searches both timed out (the second still waiting for the
    retriever, so its lock-wait span never ended), one with a timed-out and an ok search."""
    run = fixture_run()
    blind, mixed = run["requests"][1], run["requests"][2]
    blind["trace"]["spans"] += [
        span(10, "tool", 30.0, 1, name="search_corpus", status="timeout"),
        span(11, "search.lock_wait", 12.0, 10),
        span(12, "tool", 30.0, 1, name="search_corpus", status="timeout"),
        span(13, "search.lock_wait", None, 12),
        span(14, "tool", 0.1, 1, name="lookup_product", status="ok"),  # not a corpus tool
    ]
    mixed["trace"]["spans"] += [
        span(10, "tool", 30.0, 1, name="search_corpus", status="timeout"),
        span(11, "tool", 5.0, 1, name="read_chunk", status="ok"),
    ]
    assert corpus_calls(run["requests"]) == {
        "calls": 4,
        "timeouts": 3,
        "timed_out_waiting": 1,
        "requests": 2,
        "requests_without_result": 1,
    }
    run["settings"]["tool_timeout_s"] = 30.0
    run["requests"][5:7] = [blind | {"phase": "concurrent"}, mixed | {"phase": "concurrent"}]
    text = bench_section(run, "x.json")
    assert "Of their 4 corpus tool calls, 3 timed out after the 30 s tool timeout" in text
    assert "1 of them while still waiting" in text and "So 1 of the 2 requests" in text
    assert "| concurrent | 2 | 2 | 0 | 0 | 0 | 0 | 3/4 | 1/2 |" in text


def test_a_model_with_no_listed_price_leaves_the_cross_check_empty():
    run = fixture_run()
    run["requests"][1]["trace"]["spans"][1]["attrs"]["model"] = "someone/else"
    c = cost(run)
    assert c["unpriced_calls"] == 1 and c["priced_per_1000_usd"] is None


def test_the_stage_table_has_the_share_of_e2e():
    st = stages(fixture_run()["requests"][1:5])
    assert st["n"] == 4 and st["adds_up"] == 4
    assert st["mean_e2e_s"] == pytest.approx(11.0)
    assert st["groups"][RERANK]["mean_s"] == pytest.approx(4.5)
    assert st["groups"][RERANK]["share"] == pytest.approx(4.5 / 11.0)
    assert st["groups"][MODEL]["mean_s"] == pytest.approx(11.0 - 4.5 - 0.5)
    assert OTHER not in st["groups"]


def test_the_report_sections_name_the_run_and_its_numbers():
    run = fixture_run()
    bench = bench_section(run, "evals/results/bench/x.json")
    assert "[evals/results/bench/x.json](evals/results/bench/x.json)" in bench
    assert "commit abcdef1" in bench and "8 CPUs in the Docker VM" in bench
    assert (
        "| Sequential, all 2 runs | 4/4 | 10.00 s | 14.00 s | 14.00 s | 3 | 6.00 s | 7.00 s "
        in bench
    )
    assert "| concurrent | 2 | 1 | 0 | 0 | 0 | T02 timeout (timeout) |" in bench
    money = cost_section(run, "evals/results/bench/x.json")
    assert "| **Total** | **$2.00** |" in money
    assert "on 2026-12-13" in money and "1.50 h (5,400 s) on 8 CPUs" in money
    assert bench_section(run, "evals/results/bench/x.json") == bench  # deterministic


def test_report_md_has_both_sections_and_only_they_are_rewritten():
    text = (ROOT / "REPORT.md").read_text(encoding="utf-8")
    for start, end in ((BENCH_START, BENCH_END), (COST_START, COST_END)):
        assert text.count(start) == 1 and text.count(end) == 1
        new = replace_section(text, "GENERATED", start, end)
        before, after = text.split(start)[0], text.split(end)[1]
        assert new.startswith(before + start + "\n\nGENERATED\n\n" + end)
        assert new.endswith(end + after)


# the preflight


def metrics_text(app) -> str:
    return TestClient(app).get("/metrics").text


def test_the_cold_check_reads_the_model_calls_from_metrics(tmp_path):
    app = build(tmp_path, ScriptedClient([], forever=text_turn("Hi.")))
    assert bench_run.model_calls_so_far(metrics_text(app)) == 0  # series exist at 0 (S4-17)
    assert bench_run.check_cold(0, warm_ok=False) is True
    TestClient(app).post("/v1/ask", json={"question": "Hi"}, headers=DEMO)
    calls = bench_run.model_calls_so_far(metrics_text(app))
    assert calls == 1
    with pytest.raises(BenchError, match="docker compose restart api"):
        bench_run.check_cold(calls, warm_ok=False)
    assert bench_run.check_cold(calls, warm_ok=True) is False


def test_the_guard_must_have_room_for_every_request_at_its_limit():
    text = "fd_guard_spent_usd 4.0\nfd_guard_limit_usd 5.0\n"
    bench_run.check_guard(text, requests=50, max_usd=0.02)  # $1.00 fits exactly
    with pytest.raises(BenchError, match=r"\$1\.00 left"):
        bench_run.check_guard(text, requests=51, max_usd=0.02)
    with pytest.raises(BenchError, match="no stage 4 guard"):
        bench_run.check_guard("fd_redis_up 0\n", requests=1, max_usd=0.02)


def test_the_key_comes_from_api_key_or_the_bench_entry_of_api_keys(monkeypatch):
    config = load_config()
    monkeypatch.setattr(bench_run, "load_env", lambda: None)
    monkeypatch.setenv("API_KEY", "x" * 32)
    assert bench_run.api_secret(config, config.bench.key) == "x" * 32
    monkeypatch.delenv("API_KEY")
    monkeypatch.setenv("API_KEYS", f"demo:{KEYS['demo']},bench:{'b' * 32}")
    assert bench_run.api_secret(config, config.bench.key) == "b" * 32
    monkeypatch.setenv("API_KEYS", f"demo:{KEYS['demo']}")
    with pytest.raises(BenchError, match="make api-key NAME=bench"):
        bench_run.api_secret(config, config.bench.key)


def test_a_run_into_another_folder_leaves_the_committed_runs_and_report_alone(
    tmp_path, monkeypatch
):
    """`make run` (S4-22) writes its short benchmark to results/run/bench: the committed runs
    that `make bench REPORT=1` reads and REPORT.md stay as they are."""
    app = build(tmp_path, ScriptedClient([], forever=text_turn("Hi.")))
    services = app.state.services  # what /readyz checks, as after the lifespan
    services.ready, services.retriever = True, object()
    # the registry file /readyz checks: in tmp_path, since data/registry/ is gitignored and a
    # fresh checkout has none (found in the S4-24 clean clone)
    registry = tmp_path / "registry.sqlite"
    registry.write_bytes(b"")
    database = {"database": str(registry)}
    services.config = services.config.model_copy(
        update={"registry": services.config.registry.model_copy(update=database)}
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("API_KEY", KEYS["demo"])
    monkeypatch.setattr(bench_run, "prices", lambda config: {"checked": "x", "models": {}})
    committed = sorted(bench_run.RESULTS_DIR.glob("*.json"))
    report = (ROOT / "REPORT.md").read_bytes()
    out = tmp_path / "run" / "bench"
    opts = bench_run.BenchOptions(
        url="http://test", runs=0, concurrency=1, key="demo", target="test", out_dir=out
    )
    path = asyncio.run(bench_run.bench(load_config(), opts, httpx.ASGITransport(app=app)))

    assert path.parent == out
    run = bench_run.load_run(path)
    assert run["complete"] and run["settings"]["key"] == "demo"
    assert [r["phase"] for r in run["requests"]] == ["cold", "concurrent"]
    assert all(r["status"] == "done" for r in run["requests"])
    assert sorted(bench_run.RESULTS_DIR.glob("*.json")) == committed
    assert (ROOT / "REPORT.md").read_bytes() == report
    assert bench_run.shown_path(path) == str(path)  # outside the repo: the full path


def test_the_bench_script_only_keeps_the_cli_and_the_report():
    assert bench_script.write_report and bench_script.REPORT == ROOT / "REPORT.md"

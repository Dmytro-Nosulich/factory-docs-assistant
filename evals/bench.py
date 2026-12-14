"""The benchmark of the running service (S4-20; `make bench`, scripts/bench.py).

The questions of evals/bench_queries.toml (IDs of the stage 2 test set) go to the service's SSE
route, `POST /v1/ask/stream`, in three phases:
- `cold`: the first question once, as the first model request of a freshly started API process
  (the script checks that with `/metrics`);
- `sequential`: every question, `[bench] runs` times, one request at a time;
- `concurrent`: the first `[bench] concurrency` questions sent at once, like as many clients.

Each request runs in a new session (`bench-<run>-<phase><n>-<id>`), so the answer cache is
skipped (`X-Cache: bypass`, user's choice). With no stored memory, the first turn of a session
sends the same messages as a stateless request (the memory block is NO_MEMORY).

What one request records:
- on the client: `e2e_s` (sent to the `done` or `error` event), `ttft_s` (to the first `token`
  event: the first text the user sees; none when no token was streamed), `first_event_s`;
- from `done`: the status, cost and tokens the service reports, the fallback flag, the citation
  status;
- from its trace (`GET /v1/traces/{id}`, S4-16): `timing`, `stages` and the spans (names,
  durations, numbers; no text, decision 43).

The latency per stage is the spans' **self-time** (a span's duration minus its children's),
grouped by `STAGE_GROUPS`, plus the trace's unaccounted time. Tools run one after another, so
the groups of one request add up to its end-to-end time; `adds_up` checks it.

Percentiles are nearest rank (`factory_docs.metrics.percentile`, decision 12): under 100
requests, p99 is the slowest one. Cost per 1000 requests: 1000 x the mean cost the service
reported, over the cold and sequential requests, cross-checked with tokens x the price OpenRouter
lists that day. The embedding and the reranker run in the service's process: $0 per call, and
their time is reported. Rules in docs/METRICS.md ("Benchmark (stage 4)").
"""

import asyncio
import json
import time
import tomllib
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from factory_docs.config import ROOT
from factory_docs.metrics import percentile
from factory_docs.test_set import TestQuestion, load_test_set

QUERIES = ROOT / "evals" / "bench_queries.toml"
RESULTS_DIR = ROOT / "evals" / "results" / "bench"
MIN_QUERIES = 20  # the course asks for at least 20 different requests
STREAM = "/v1/ask/stream"
PER = 1000
PHASES = ("cold", "sequential", "concurrent")
PHASE_CODE = {"cold": "c", "sequential": "s", "concurrent": "p"}
TRACE_POLL_S = 0.1

# Span name -> stage group, for the breakdown by stage. Every span the code opens must be here
# (tests/test_bench.py scans src/ for them); a name that is not lands in OTHER and is listed.
MODEL = "model"
RERANK = "rerank"
SEARCH = "search (embed, vector, BM25, fuse, read)"
LOCK_WAIT = "search lock wait"
TOOLS = "tools, other (registry over MCP)"
MCP = "MCP server start and stop"
GUARDRAILS = "guardrails and PII"
GATEWAY = "gateway and state (Redis)"
AGENT_CODE = "agent code"
UNACCOUNTED = "outside any span"
OTHER = "other spans"
STAGE_GROUPS: dict[str, str] = {
    "model.call": MODEL,
    "model.attempt": MODEL,
    "memory.summary": MODEL,
    "search.rerank": RERANK,
    "search.embed": SEARCH,
    "search.vector": SEARCH,
    "search.bm25": SEARCH,
    "search.fuse": SEARCH,
    "read_chunk.fetch": SEARCH,
    "search.lock_wait": LOCK_WAIT,
    "tool": TOOLS,
    "mcp.start": MCP,
    "mcp.stop": MCP,
    "pii.mask": GUARDRAILS,
    "guardrails.input": GUARDRAILS,
    "guardrails.documents": GUARDRAILS,
    "guardrails.output": GUARDRAILS,
    "quota.admit": GATEWAY,
    "quota.charge": GATEWAY,
    "cache.lookup": GATEWAY,
    "cache.store": GATEWAY,
    "cache.stale": GATEWAY,
    "session.lock_wait": GATEWAY,
    "memory.load": GATEWAY,
    "memory.save": GATEWAY,
    "trace.save": GATEWAY,
    "agent": AGENT_CODE,
    "citations.check": AGENT_CODE,
}
GROUP_ORDER = [MODEL, RERANK, SEARCH, LOCK_WAIT, TOOLS, MCP, GUARDRAILS, GATEWAY, AGENT_CODE]
GROUP_ORDER += [UNACCOUNTED, OTHER]


class BenchError(Exception):
    """The benchmark cannot run, or its file is not a benchmark run."""


# --- the questions ------------------------------------------------------------------------


@dataclass(frozen=True)
class BenchQuery:
    id: str
    question: str
    language: str
    category: str


def load_bench_queries(
    path: Path = QUERIES, test_set: Sequence[TestQuestion] | None = None
) -> list[BenchQuery]:
    """The questions the IDs in `path` name, in file order. test_set: the questions to look
    them up in (default: evals/test_set.toml). Raises BenchError on a bad file, an unknown or
    repeated ID, or fewer than MIN_QUERIES."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise BenchError(f"{path.name}: not valid TOML: {e}") from e
    ids = data.get("ids")
    if set(data) != {"ids"} or not isinstance(ids, list):
        raise BenchError(f"{path.name}: must hold only `ids`, a list of test-set IDs")
    if not all(isinstance(i, str) for i in ids):
        raise BenchError(f"{path.name}: every ID must be a string")
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        raise BenchError(f"{path.name}: repeated IDs {', '.join(repeated)}")
    known = {q.id: q for q in (load_test_set() if test_set is None else test_set)}
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise BenchError(f"{path.name}: not in the test set: {', '.join(unknown)}")
    if len(ids) < MIN_QUERIES:
        raise BenchError(f"{path.name}: {len(ids)} questions, at least {MIN_QUERIES} needed")
    return [
        BenchQuery(i, known[i].question, known[i].language, known[i].category.value) for i in ids
    ]


# --- the client ---------------------------------------------------------------------------


class SseParser:
    """Server-sent events, one line at a time: `event:` and `data:` lines, then a blank line.
    The service sends one JSON `data` line per event (service/streaming.py `sse`)."""

    def __init__(self) -> None:
        self._kind: str | None = None
        self._data: list[str] = []

    def feed(self, line: str) -> tuple[str, dict] | None:
        """The event this line completes, or None."""
        line = line.rstrip("\r")
        if not line:
            if self._kind is None and not self._data:
                return None
            kind, data = self._kind or "message", "\n".join(self._data)
            self._kind, self._data = None, []
            return kind, json.loads(data)
        if line.startswith(":"):  # a comment
            return None
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            self._kind = value
        elif name == "data":
            self._data.append(value)
        return None


def parse_sse(text: str) -> list[tuple[str, dict]]:
    parser = SseParser()
    return [e for line in text.split("\n") if (e := parser.feed(line)) is not None]


def session_name(stamp: str, phase: str, run: int, query_id: str) -> str:
    """A new session per request, so the cache is skipped; `memory.SESSION_NAME` allows it."""
    return f"bench-{stamp}-{PHASE_CODE[phase]}{run}-{query_id}"


def error_code(raw: bytes) -> str | None:
    """The `error.code` of the service's error envelope, if the body is one."""
    try:
        return json.loads(raw)["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None


ANSWER_FIELDS = (
    "stop_reason",
    "partial",
    "citations",
    "fallback",
    "degraded",
    "model_calls",
    "tokens",
    "cost_usd",
    "elapsed_s",
)


async def stream_one(
    http: httpx.AsyncClient,
    query: BenchQuery,
    phase: str,
    run: int,
    session_id: str,
    timeout_s: float,
    clock: Callable[[], float] = time.perf_counter,
    keep_text: bool = False,
) -> dict:
    """Send one question to the stream route and time it on the client. Never raises for the
    service's or the network's failures: they are recorded as the request's status (done,
    error, http_error, timeout or transport). keep_text: also keep the answer text, for scoring
    (S5-02); the benchmark keeps none."""
    record: dict = {
        "phase": phase,
        "run": run,
        "query_id": query.id,
        "language": query.language,
        "category": query.category,
        "session_id": session_id,
        "status": None,
        "http_status": None,
        "error_code": None,
        "trace_id": None,
        "x_cache": None,
    }
    body = {"question": query.question, "session_id": session_id}
    t0 = clock()
    first_event = ttft = end = None
    terminal: tuple[str, dict] | None = None
    try:
        async with http.stream("POST", STREAM, json=body, timeout=timeout_s) as response:
            record["http_status"] = response.status_code
            record["x_cache"] = response.headers.get("X-Cache")
            record["trace_id"] = response.headers.get("X-Trace-Id")
            if response.status_code != 200:
                record["status"] = "http_error"
                record["error_code"] = error_code(await response.aread())
            else:
                parser, buffer = SseParser(), ""
                async for text in response.aiter_text():
                    buffer += text
                    *lines, buffer = buffer.split("\n")
                    for line in lines:
                        event = parser.feed(line)
                        if event is None:
                            continue
                        now = clock() - t0
                        first_event = now if first_event is None else first_event
                        if event[0] == "token" and ttft is None:
                            ttft = now
                        if event[0] in ("done", "error"):
                            terminal, end = event, now
    except httpx.TimeoutException:
        record["status"] = "timeout"
    except httpx.HTTPError as e:
        record["status"] = "transport"
        record["error_code"] = type(e).__name__
    elapsed = end if end is not None else clock() - t0
    record["client"] = {
        "e2e_s": round(elapsed, 4),
        "first_event_s": None if first_event is None else round(first_event, 4),
        "ttft_s": None if ttft is None else round(ttft, 4),
    }
    if record["status"] is None:
        if terminal is None:
            record["status"] = "no_terminal_event"
        elif terminal[0] == "done":
            record["status"] = "done"
            data = terminal[1]
            record["answer"] = {f: data.get(f) for f in ANSWER_FIELDS}
            record["answer"]["blocked"] = (data.get("guardrails") or {}).get("blocked")
            if keep_text:
                record["answer"]["text"] = data.get("answer")
            record["trace_id"] = data.get("trace_id") or record["trace_id"]
        else:
            record["status"] = "error"
            data = terminal[1]
            record["error_code"] = (data.get("error") or {}).get("code")
            record["trace_id"] = data.get("trace_id") or record["trace_id"]
    return record


async def fetch_trace(
    http: httpx.AsyncClient, trace_id: str, wait_s: float, clock=time.perf_counter
) -> dict | None:
    """The request's trace from `GET /v1/traces/{id}`, once its spans are written (they go in
    when the request ends, just after the last event). After wait_s, whatever is there."""
    deadline = clock() + wait_s
    trace = None
    while True:
        response = await http.get(f"/v1/traces/{trace_id}")
        if response.status_code == 200:
            trace = response.json()
            if "timing" in trace:
                return trace
        if clock() >= deadline:
            return trace
        await asyncio.sleep(TRACE_POLL_S)


def trace_part(trace: Mapping | None) -> dict | None:
    """What the run file keeps of a trace: the timing, the stage totals and the spans (their
    attributes are numbers and names only, S4-16)."""
    if trace is None or "timing" not in trace:
        return None
    return {
        "timing": trace["timing"],
        "stages": trace.get("stages") or {},
        "spans": trace.get("spans") or [],
    }


async def with_trace(http: httpx.AsyncClient, record: dict, wait_s: float) -> dict:
    record["trace"] = None
    if record.get("trace_id"):
        record["trace"] = trace_part(await fetch_trace(http, record["trace_id"], wait_s))
    return record


async def run_phases(
    http: httpx.AsyncClient,
    queries: Sequence[BenchQuery],
    stamp: str,
    runs: int,
    concurrency: int,
    timeout_s: float,
    trace_wait_s: float,
    cold: bool = True,
    report: Callable[[dict], None] = lambda record: None,
) -> list[dict]:
    """Every request of a benchmark, in order: the cold one (when `cold`), the sequential runs,
    then the concurrent clients. report(record): after each request, for progress lines."""
    records: list[dict] = []

    async def one(query: BenchQuery, phase: str, run: int) -> dict:
        name = session_name(stamp, phase, run, query.id)
        return await stream_one(http, query, phase, run, name, timeout_s)

    if cold:
        records.append(await with_trace(http, await one(queries[0], "cold", 1), trace_wait_s))
        report(records[-1])
    for run in range(1, runs + 1):
        for query in queries:
            record = await one(query, "sequential", run)
            records.append(await with_trace(http, record, trace_wait_s))
            report(records[-1])
    if concurrency:
        started = await asyncio.gather(*(one(q, "concurrent", 1) for q in queries[:concurrency]))
        for record in started:
            records.append(await with_trace(http, record, trace_wait_s))
            report(records[-1])
    return records


# --- the stages ---------------------------------------------------------------------------


def stage_seconds(trace: Mapping) -> tuple[dict[str, float], list[str]]:
    """Seconds per stage group of one request: the self-time of its spans (duration minus its
    children's), grouped by STAGE_GROUPS, plus the unaccounted time; and the span names that are
    in no group (counted in OTHER). A span still open at the end (a tool left running after its
    timeout) has no duration, so its time stays in its parent."""
    spans = trace.get("spans") or []
    children: dict[int, float] = defaultdict(float)
    for s in spans:
        if s["parent"] is not None and s["duration_s"] is not None:
            children[s["parent"]] += s["duration_s"]
    groups: dict[str, float] = defaultdict(float)
    unknown: set[str] = set()
    for s in spans:
        if s["duration_s"] is None:
            continue
        group = STAGE_GROUPS.get(s["name"])
        if group is None:
            unknown.add(s["name"])
            group = OTHER
        groups[group] += max(0.0, s["duration_s"] - children[s["id"]])
    groups[UNACCOUNTED] += (trace.get("timing") or {}).get("unaccounted_s") or 0.0
    return dict(groups), sorted(unknown)


def adds_up(trace: Mapping, rel: float = 0.01, floor_s: float = 0.005) -> bool:
    """The stage groups sum to the end-to-end time, within rel of it (at least floor_s)."""
    e2e = trace["timing"]["e2e_s"]
    total = sum(stage_seconds(trace)[0].values())
    return abs(total - e2e) <= max(rel * e2e, floor_s)


def answer_ttft(trace: Mapping) -> float | None:
    """When the first token of the answer itself came, from the request's start on the server:
    the start of the last model call plus its own time to the first token. A tool step may
    stream text before its tool calls, so the client's first token can come much earlier. None
    when the last call streamed no token."""
    calls = [
        s
        for s in trace.get("spans") or []
        if s["name"] == "model.call" and s["duration_s"] is not None
    ]
    if not calls:
        return None
    last = max(calls, key=lambda s: s["start_s"])
    ttft = last["attrs"].get("ttft_s")
    return None if ttft is None else last["start_s"] + ttft


def model_calls(trace: Mapping) -> list[dict]:
    """The attributes of each finished model call (tokens, cost, TTFT, latency, the model)."""
    return [
        dict(s["attrs"])
        for s in trace.get("spans") or []
        if s["name"] == "model.call" and s["duration_s"] is not None
    ]


# --- the summaries ------------------------------------------------------------------------


def pct(values: Sequence[float], p: float) -> float | None:
    return percentile(list(values), p) if values else None


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def answered(records: Sequence[Mapping]) -> list[Mapping]:
    return [r for r in records if r["status"] == "done"]


def of_phase(run: Mapping, phase: str, number: int | None = None) -> list[Mapping]:
    return [
        r for r in run["requests"] if r["phase"] == phase and (number is None or r["run"] == number)
    ]


def latency(records: Sequence[Mapping]) -> dict:
    """Client-side times of the answered requests: n, then p50 / p95 / p99 of the end-to-end
    time, the time to the first token and the time to the first event."""
    done = answered(records)
    e2e = [r["client"]["e2e_s"] for r in done]
    ttft = [r["client"]["ttft_s"] for r in done if r["client"]["ttft_s"] is not None]
    first = [r["client"]["first_event_s"] for r in done if r["client"]["first_event_s"] is not None]
    answer = [a for r in done if r.get("trace") and (a := answer_ttft(r["trace"])) is not None]
    out = {
        "requests": len(records),
        "answered": len(done),
        "ttft_n": len(ttft),
        "answer_ttft_n": len(answer),
    }
    for name, values in (
        ("e2e", e2e),
        ("ttft", ttft),
        ("first_event", first),
        ("answer_ttft", answer),
    ):
        for p in (50, 95, 99):
            out[f"{name}_p{p}"] = pct(values, p)
    out["e2e_mean"] = mean(e2e)
    return out


def outcomes(records: Sequence[Mapping]) -> dict:
    done = answered(records)
    failed = [r for r in records if r["status"] != "done"]
    return {
        "requests": len(records),
        "answered": len(done),
        "partial": sum(bool(r["answer"]["partial"]) for r in done),
        "fallback": sum(bool(r["answer"]["fallback"]) for r in done),
        "degraded": sum(bool(r["answer"]["degraded"]) for r in done),
        "blocked": sum(bool(r["answer"]["blocked"]) for r in done),
        "citations_failed": sum(r["answer"]["citations"] == "failed" for r in done),
        "cache_not_bypassed": sum(r.get("x_cache") not in (None, "bypass") for r in records),
        "failed": [
            {"query_id": r["query_id"], "status": r["status"], "code": r["error_code"]}
            for r in failed
        ],
    }


def traced(records: Sequence[Mapping]) -> list[Mapping]:
    return [r for r in answered(records) if r.get("trace")]


def stages(records: Sequence[Mapping]) -> dict:
    """Per stage group over the answered, traced requests: mean seconds per request, its share
    of the mean end-to-end time, and p50 / p95 per request. Also: how many traces add up, and
    the span names that are in no group."""
    rows = traced(records)
    per_request = [stage_seconds(r["trace"]) for r in rows]
    unknown = sorted({name for _, names in per_request for name in names})
    e2e = [r["trace"]["timing"]["e2e_s"] for r in rows]
    mean_e2e = mean(e2e)
    groups = {}
    for group in GROUP_ORDER:
        values = [g.get(group, 0.0) for g, _ in per_request]
        if group == OTHER and not any(values):
            continue
        avg = mean(values)
        groups[group] = {
            "mean_s": avg,
            "share": (avg / mean_e2e) if avg is not None and mean_e2e else None,
            "p50_s": pct(values, 50),
            "p95_s": pct(values, 95),
        }
    return {
        "n": len(rows),
        "mean_e2e_s": mean_e2e,
        "groups": groups,
        "adds_up": sum(adds_up(r["trace"]) for r in rows),
        "unknown_spans": unknown,
    }


def stage_total(record: Mapping, name: str) -> float:
    return ((record["trace"].get("stages") or {}).get(name) or {}).get("total_s") or 0.0


def model_summary(records: Sequence[Mapping]) -> dict:
    """The model calls of the answered, traced requests: how many, per request, and their own
    time to the first token (S4-03: measured by the client inside the service) and latency."""
    rows = traced(records)
    calls = [c for r in rows for c in model_calls(r["trace"])]
    ttft = [c["ttft_s"] for c in calls if c.get("ttft_s") is not None]
    latency_s = [c["latency_s"] for c in calls if c.get("latency_s") is not None]
    return {
        "requests": len(rows),
        "calls": len(calls),
        "per_request": (len(calls) / len(rows)) if rows else None,
        "ttft_n": len(ttft),
        "ttft_p50": pct(ttft, 50),
        "ttft_p95": pct(ttft, 95),
        "ttft_p99": pct(ttft, 99),
        "latency_p50": pct(latency_s, 50),
        "latency_p95": pct(latency_s, 95),
    }


def lock_wait(records: Sequence[Mapping]) -> dict:
    """The time each answered request waited for the retriever behind other requests."""
    waits = [stage_total(r, "search.lock_wait") for r in traced(records)]
    return {"n": len(waits), "p50_s": pct(waits, 50), "max_s": max(waits) if waits else None}


CORPUS_TOOLS = ("search_corpus", "read_chunk")  # the tools that wait for the retriever


def corpus_calls(records: Sequence[Mapping]) -> dict:
    """The corpus tool calls of the answered, traced requests: how many, how many timed out
    (`[tools] timeout_s`), and how many of those were still waiting for the retriever (their
    `search.lock_wait` span never ended); and how many requests called a corpus tool and got a
    result from none of its calls."""
    calls = timeouts = waiting = searched = no_result = 0
    for r in traced(records):
        spans = r["trace"]["spans"]
        tools = [t for t in spans if t["name"] == "tool" and t["attrs"].get("name") in CORPUS_TOOLS]
        if not tools:
            continue
        searched += 1
        calls += len(tools)
        timed_out = {t["id"] for t in tools if t["attrs"].get("status") == "timeout"}
        timeouts += len(timed_out)
        waiting += sum(
            1
            for w in spans
            if w["name"] == "search.lock_wait"
            and w["duration_s"] is None
            and w["parent"] in timed_out
        )
        no_result += all(t["attrs"].get("status") != "ok" for t in tools)
    return {
        "calls": calls,
        "timeouts": timeouts,
        "timed_out_waiting": waiting,
        "requests": searched,
        "requests_without_result": no_result,
    }


def model_key(slug: str | None, prices: Mapping[str, Mapping]) -> str | None:
    """The config key of the model a span names (the provider may add a dated suffix)."""
    if not slug:
        return None
    for key, entry in prices.items():
        if slug == key or slug.startswith(entry["slug"]):
            return key
    return None


def cost(run: Mapping) -> dict:
    """Cost of the cold and sequential requests that were answered (the concurrent phase may
    stop on limits, so it is reported apart): per request and per 1000 requests, as the service
    reported it, and as tokens x the listed price; the tokens; and the local embedding and
    rerank time."""
    prices = run["prices"]["models"]
    rows = answered(of_phase(run, "cold") + of_phase(run, "sequential"))
    reported = [r["answer"]["cost_usd"] or 0.0 for r in rows]
    tokens: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    unpriced = 0
    for r in rows:
        for call in model_calls(r["trace"]) if r.get("trace") else []:
            key = model_key(call.get("model"), prices)
            if key is None:
                unpriced += 1
                continue
            tokens[key][0] += call.get("prompt_tokens") or 0
            tokens[key][1] += call.get("completion_tokens") or 0
    priced = 0.0
    for key, (prompt, completion) in tokens.items():
        entry = prices[key]
        priced += (prompt * entry["listed_in"] + completion * entry["listed_out"]) / 1e6
    with_trace = traced(rows)
    embed = [stage_total(r, "search.embed") for r in with_trace]
    rerank = [stage_total(r, "search.rerank") for r in with_trace]
    n = len(rows)
    spent = sum((r.get("answer") or {}).get("cost_usd") or 0.0 for r in run["requests"])
    return {
        "n": n,
        "reported_mean_usd": mean(reported),
        "reported_p50_usd": pct(reported, 50),
        "reported_max_usd": max(reported) if reported else None,
        "per_1000_usd": PER * mean(reported) if reported else None,
        "priced_per_1000_usd": PER * priced / n if n and not unpriced else None,
        "unpriced_calls": unpriced,
        "tokens": {k: {"prompt": v[0], "completion": v[1]} for k, v in sorted(tokens.items())},
        "prompt_tokens_mean": sum(v[0] for v in tokens.values()) / n if n else None,
        "completion_tokens_mean": sum(v[1] for v in tokens.values()) / n if n else None,
        "embed_s_per_1000": PER * mean(embed) if embed else None,
        "rerank_s_per_1000": PER * mean(rerank) if rerank else None,
        "fallback_answers": sum(bool(r["answer"]["fallback"]) for r in rows),
        "bench_spent_usd": spent,
    }


def summarize(run: Mapping) -> dict:
    sequential = of_phase(run, "sequential")
    return {
        "latency": {
            "cold": latency(of_phase(run, "cold")),
            "sequential": latency(sequential),
            "runs": {
                n: latency(of_phase(run, "sequential", n))
                for n in range(1, run["settings"]["runs"] + 1)
            },
            "concurrent": latency(of_phase(run, "concurrent")),
        },
        "outcomes": {phase: outcomes(of_phase(run, phase)) for phase in PHASES},
        "corpus": {phase: corpus_calls(of_phase(run, phase)) for phase in PHASES},
        "stages": {phase: stages(of_phase(run, phase)) for phase in PHASES},
        "model": model_summary(sequential),
        "lock_wait": {
            "sequential": lock_wait(sequential),
            "concurrent": lock_wait(of_phase(run, "concurrent")),
        },
        "concurrent_wall_s": concurrent_wall(run),
        "cost": cost(run),
    }


def concurrent_wall(run: Mapping) -> float | None:
    """From the concurrent clients' start to the last one's end (they all start together)."""
    rows = of_phase(run, "concurrent")
    return max((r["client"]["e2e_s"] for r in rows), default=None)


# --- REPORT.md ----------------------------------------------------------------------------

BENCH_START = "<!-- bench:start (generated by `make bench`; edits here are overwritten) -->"
BENCH_END = "<!-- bench:end -->"
COST_START = "<!-- bench-cost:start (generated by `make bench`; edits here are overwritten) -->"
COST_END = "<!-- bench-cost:end -->"


def s(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f} s"


def share(value: float | None) -> str:
    return "-" if value is None else f"{100 * value:.1f} %"


def usd(value: float | None, digits: int = 4) -> str:
    return "-" if value is None else f"${value:.{digits}f}"


def latency_row(label: str, row: Mapping) -> str:
    n = f"{row['answered']}/{row['requests']}"
    cells = [
        label,
        n,
        s(row["e2e_p50"]),
        s(row["e2e_p95"]),
        s(row["e2e_p99"]),
        str(row["ttft_n"]),
        s(row["ttft_p50"]),
        s(row["ttft_p99"]),
        str(row["answer_ttft_n"]),
        s(row["answer_ttft_p50"]),
        s(row["answer_ttft_p99"]),
    ]
    return "| " + " | ".join(cells) + " |"


def settings_lines(run: Mapping, run_path: str) -> list[str]:
    st = run["settings"]
    env = st["environment"]
    agent = st["agent"]
    cpus = env.get("docker_ncpu")
    where = f"{st['target']}" + (f", {cpus} CPUs in the Docker VM" if cpus else "")
    queries = st["queries"]
    return [
        f"Run [{run_path}]({run_path}), {run['created_at'][:10]}, commit "
        f"{((run.get('git') or {}).get('commit') or 'unknown')[:7]}. "
        f"Service: {where} ({st['url']}). Client: {env.get('client_platform')}.",
        "",
        f"- Questions: {len(queries)} different ones, the stage 2 test set "
        f"({queries[0]}-{queries[-1]}, `evals/bench_queries.toml`), in "
        f"{len({r['language'] for r in run['requests']})} languages.",
        f"- Phases: 1 cold request ({queries[0]}, the API's first model request since it "
        f"started: {'checked' if st['cold_checked'] else 'NOT checked, the API was warm'}), "
        f"then {st['runs']} runs of all {len(queries)} one at a time, then "
        f"{st['concurrency']} clients at once.",
        "- Each request is a new session, so the answer cache is skipped (a cache hit takes "
        "about 3 ms and $0, S4-08).",
        f"- Agent: {agent['model']} with prompt {agent['prompt']} {agent['prompt_version']}, "
        f"fallback {st['fallback_model'] or 'none'}. Search: {st['search']['embedding']} "
        f"embedding, hybrid search, {st['search']['reranker']} reranking "
        f"{st['search']['rerank_candidates']} candidates, all on the CPU.",
    ]


def bench_section(run: Mapping, run_path: str) -> str:
    sm = summarize(run)
    lat = sm["latency"]
    head = [
        "| Phase | Answered | e2e p50 | e2e p95 | e2e p99 | TTFT n | TTFT p50 | TTFT p99 "
        "| Answer token n | Answer token p50 | Answer token p99 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    rows = [latency_row("Cold (first request)", lat["cold"])]
    rows.append(latency_row(f"Sequential, all {run['settings']['runs']} runs", lat["sequential"]))
    rows += [latency_row(f"Sequential, run {n}", row) for n, row in lat["runs"].items()]
    rows.append(
        latency_row(f"Concurrent, {run['settings']['concurrency']} at once", lat["concurrent"])
    )
    st = sm["stages"]
    seq, cold, conc = st["sequential"], st["cold"], st["concurrent"]
    stage_rows = [
        "| Stage | Cold | Sequential: mean | Share | p50 | p95 | Concurrent: mean |",
        "|---|---|---|---|---|---|---|",
    ]
    for group, row in seq["groups"].items():
        cold_mean = (cold["groups"].get(group) or {}).get("mean_s")
        conc_mean = (conc["groups"].get(group) or {}).get("mean_s")
        stage_rows.append(
            f"| {group} | {s(cold_mean, 3)} | {s(row['mean_s'], 3)} | {share(row['share'])} "
            f"| {s(row['p50_s'], 3)} | {s(row['p95_s'], 3)} | {s(conc_mean, 3)} |"
        )
    stage_rows.append(
        f"| **end to end** | {s(cold['mean_e2e_s'], 3)} | {s(seq['mean_e2e_s'], 3)} | 100 % "
        f"| | | {s(conc['mean_e2e_s'], 3)} |"
    )
    model = sm["model"]
    out = sm["outcomes"]
    lines = [
        *settings_lines(run, run_path),
        "",
        "**Latency.** End to end (e2e), on the client: from sending the question to the "
        "`done` event. TTFT, on the client: to the first `token` event, the first text the "
        'user sees. The model may write a line ("Let me search...") before its tool calls, '
        "so this can come long before the answer. Answer token, from the trace: when the "
        "first token of the last model call came, counted from the request's start on the "
        "server, so it includes every tool call before the answer. n counts the answers that "
        "have one. Percentiles are nearest rank, so with fewer than 100 requests p99 is the "
        "slowest one.",
        "",
        *head,
        *rows,
        "",
        f"**By stage** (from each request's trace: the spans' own time, without their "
        f"children's; mean seconds per answered request, sequential n = {seq['n']}). The "
        f"stages of {seq['adds_up']} of {seq['n']} sequential traces add up to their "
        f"end-to-end time within 1 %.",
        "",
        *stage_rows,
        "",
        f"**Model calls** (sequential): {model['calls']} calls, "
        f"{model['per_request']:.2f} per request. Their own time to the first token, "
        f"measured inside the service: p50 {s(model['ttft_p50'])}, p95 {s(model['ttft_p95'])}, "
        f"p99 {s(model['ttft_p99'])} (n = {model['ttft_n']}). A whole call: p50 "
        f"{s(model['latency_p50'])}, p95 {s(model['latency_p95'])}."
        if model["calls"]
        else "**Model calls:** none traced.",
        "",
        concurrent_paragraph(run, sm),
        "",
        "| Phase | Requests | Answered | Partial | Fallback | Citations failed | Failed "
        "| Corpus calls timed out | Searched, no result |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for phase in PHASES:
        o = out[phase]
        failed = ", ".join(
            f"{f['query_id']} {f['status']}" + (f" ({f['code']})" if f["code"] else "")
            for f in o["failed"]
        )
        k = sm["corpus"][phase]
        lines.append(
            f"| {phase} | {o['requests']} | {o['answered']} | {o['partial']} | {o['fallback']} "
            f"| {o['citations_failed']} | {failed or 0} | {k['timeouts']}/{k['calls']} "
            f"| {k['requests_without_result']}/{k['requests']} |"
        )
    unknown = sorted({n for phase in PHASES for n in st[phase]["unknown_spans"]})
    if unknown:
        lines += ["", f"Spans in no stage group: {', '.join(unknown)}."]
    not_bypassed = sum(out[p]["cache_not_bypassed"] for p in PHASES)
    if not_bypassed:
        lines += ["", f"Requests the cache did not skip: {not_bypassed}."]
    return "\n".join(lines)


def concurrent_paragraph(run: Mapping, sm: Mapping) -> str:
    """What happened when the clients sent at once: the answers, the corpus tool timeouts and
    the wait for the one retriever, in words generated from the numbers."""
    n = run["settings"]["concurrency"]
    o, k = sm["outcomes"]["concurrent"], sm["corpus"]["concurrent"]
    waits = sm["lock_wait"]
    timeout = run["settings"].get("tool_timeout_s")
    after = f"after the {timeout:g} s tool timeout" if timeout else "after the tool timeout"
    parts = [
        f"**{n} clients at once.** {o['answered']} of {o['requests']} got an answer, the last "
        f"after {s(sm['concurrent_wall_s'])}. The searches of all requests share one retriever "
        "and run one at a time."
    ]
    if k["timeouts"]:
        parts.append(
            f"Of their {k['calls']} corpus tool calls, {k['timeouts']} timed out {after} "
            f"(`[tools] timeout_s`), {k['timed_out_waiting']} of them while still waiting for "
            f"the retriever. So {k['requests_without_result']} of the {k['requests']} requests "
            "that searched got no search result at all and answered without one. A call that "
            "timed out keeps running in the background (a thread cannot be stopped), so it "
            "still takes its turn at the retriever. A wait that ended in a timeout has no end "
            'in the trace, so its time shows under the tool\'s own time ("tools, other"), not '
            'under "search lock wait".'
        )
    parts.append(
        f"The longest wait for the retriever that did end: "
        f"{s(waits['concurrent']['max_s'])} in one request (sequential: "
        f"{s(waits['sequential']['max_s'])})."
    )
    return " ".join(parts)


def cost_section(run: Mapping, run_path: str) -> str:
    c = summarize(run)["cost"]
    prices = run["prices"]
    price_rows = [
        "| Model | Listed on OpenRouter (in / out per 1M tokens) | In config.toml | Tokens "
        "(prompt / completion) |",
        "|---|---|---|---|",
    ]
    for key, entry in prices["models"].items():
        used = c["tokens"].get(key, {"prompt": 0, "completion": 0})
        price_rows.append(
            f"| {key} (`{entry['slug']}`) | ${entry['listed_in']:.2f} / ${entry['listed_out']:.2f} "
            f"| ${entry['config_in']:.2f} / ${entry['config_out']:.2f} "
            f"| {used['prompt']:,} / {used['completion']:,} |"
        )
    cpus = run["settings"]["environment"].get("docker_ncpu")
    on = f"on {cpus} CPUs" if cpus else "on the service's CPU"
    hours = lambda v: "-" if v is None else f"{v / 3600:.2f} h ({v:,.0f} s)"  # noqa: E731
    rows = [
        "| Part | $ per 1000 requests | Note |",
        "|---|---|---|",
        f"| Model calls | {usd(c['per_1000_usd'], 2)} | as the service reported them "
        f"(OpenRouter's cost); tokens x listed price: {usd(c['priced_per_1000_usd'], 2)} |",
        f"| Query embedding | $0 | local ({run['settings']['search']['embedding']}), "
        f"{hours(c['embed_s_per_1000'])} {on} per 1000 requests |",
        f"| Rerank | $0 | local ({run['settings']['search']['reranker']}), "
        f"{hours(c['rerank_s_per_1000'])} {on} per 1000 requests |",
        "| LLM judge | $0 | not in the request path: it grades only the stage 2 eval runs |",
        f"| **Total** | **{usd(c['per_1000_usd'], 2)}** | without cache hits, which cost $0 |",
    ]
    lines = [
        f"From the benchmark run [{run_path}]({run_path}): the {c['n']} answered cold and "
        f"sequential requests, each one answered by the agent (no cache). Prices were read from "
        f"OpenRouter's `GET /api/v1/models` on {prices['checked']}, when the run started.",
        "",
        *price_rows,
        "",
        *rows,
        "",
        f"Per request: mean {usd(c['reported_mean_usd'])}, p50 {usd(c['reported_p50_usd'])}, "
        f"max {usd(c['reported_max_usd'])}, with "
        f"{c['prompt_tokens_mean']:,.0f} prompt and {c['completion_tokens_mean']:,.0f} "
        f"completion tokens on average. {c['fallback_answers']} of them came from the fallback "
        f"model. The embedding and the reranker run in the API process, so their cost is the "
        f"server's CPU time, given here as time, with no price assumed. The whole benchmark, "
        f"the concurrent phase included, cost {usd(c['bench_spent_usd'])}."
        if c["n"]
        else "No answered requests.",
    ]
    if c["unpriced_calls"]:
        lines += ["", f"Model calls with no listed price: {c['unpriced_calls']}."]
    return "\n".join(lines)


def run_path_of(path: Path) -> str:
    return path.resolve().relative_to(ROOT).as_posix()


def load_run(path: Path) -> dict:
    run = json.loads(path.read_text(encoding="utf-8"))
    if run.get("kind") != "bench_run":
        raise BenchError(f"{path.name} is not a benchmark run")
    return run

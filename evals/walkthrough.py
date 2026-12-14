"""One request through every layer (S5-05): the parts of `make walkthrough` that need no stack.

The walkthrough (scripts/walkthrough.py) sends, to the running compose stack:
1. one question with a made-up email to the stream route, with no session, so the answer cache
   applies (it must be a miss);
2. the same question again (a cache hit);
3. the `make run` job sample (evals/service_run.job_sample);
4. a question to a throwaway second API container whose main model fails (MODEL_FAULTS), so the
   fallback model answers.
It keeps each request's saved trace (GET /v1/traces/{id}) and what the request moved on
/metrics, and writes one committed record that the README section "One request through every
layer" quotes; tests/test_readme.py checks the quote against it.

Here: the stream client (no session, unlike evals.bench.stream_one, which the benchmark needs as
it is), the mapping of a trace to the 13 steps of the README layer diagram, and the PII check
that refuses to save a record holding the raw personal data.
"""

import json
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping

import httpx

from evals.bench import STREAM, SseParser, error_code
from evals.service_run import series

# The steps of the README diagram ("Architecture: the layers", S4-19) that a trace shows, each
# with the spans that show it. Step 1 (the API key) is the trace's caller, not a span.
STEPS: tuple[tuple[int, str, tuple[str, ...]], ...] = (
    (1, "API key", ()),
    (2, "mask personal data", ("pii.mask",)),
    (3, "admit: rate limit and budgets", ("quota.admit",)),
    (4, "input check", ("guardrails.input",)),
    (5, "answer cache", ("cache.lookup",)),
    (6, "session lock", ("session.lock_wait",)),
    (7, "build the request: memory, MCP server", ("memory.load", "mcp.start")),
    (8, "tool calls", ("tool",)),
    (9, "model calls", ("model.call",)),
    (10, "citation check", ("citations.check",)),
    (11, "output checks", ("guardrails.output",)),
    (12, "charge, store in the cache", ("quota.charge", "cache.store")),
    (13, "save the trace", ("trace.save",)),
)
NOT_RUN = "not run"


# --- the stream client ---------------------------------------------------------------------


async def stream_ask(
    http: httpx.AsyncClient,
    question: str,
    timeout_s: float,
    clock: Callable[[], float] = time.perf_counter,
) -> dict:
    """POST the question to the stream route with no session_id, and keep what a reader of the
    README needs: the headers, the events by type, the tools in order, the client times and the
    whole `done` payload. Never raises for the service's or the network's failures: they are the
    record's status (done, error, http_error, timeout or transport)."""
    record: dict = {
        "route": f"POST {STREAM}",
        "question": question,
        "status": None,
        "http_status": None,
        "error_code": None,
        "x_cache": None,
        "trace_id": None,
        "events": {},
        "tools": [],
        "client": {},
        "done": None,
    }
    events: Counter = Counter()
    t0 = clock()
    first_event = first_token = end = None
    terminal: tuple[str, dict] | None = None
    try:
        body = {"question": question}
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
                        kind, data = event
                        now = clock() - t0
                        events[kind] += 1
                        first_event = now if first_event is None else first_event
                        if kind == "token" and first_token is None:
                            first_token = now
                        if kind == "tool":
                            record["tools"].append(
                                {k: data.get(k) for k in ("step", "name", "status", "duration_s")}
                            )
                        if kind in ("done", "error"):
                            terminal, end = event, now
    except httpx.TimeoutException:
        record["status"] = "timeout"
    except httpx.HTTPError as e:
        record["status"] = "transport"
        record["error_code"] = type(e).__name__
    record["events"] = dict(events)
    record["client"] = {
        "e2e_s": round(end if end is not None else clock() - t0, 4),
        "first_event_s": None if first_event is None else round(first_event, 4),
        "first_token_s": None if first_token is None else round(first_token, 4),
    }
    if record["status"] is None:
        if terminal is None:
            record["status"] = "no_terminal_event"
        else:
            kind, data = terminal
            record["status"] = kind
            if kind == "done":
                record["done"] = data
            else:
                record["error_code"] = (data.get("error") or {}).get("code")
            record["trace_id"] = data.get("trace_id") or record["trace_id"]
    return record


async def ask_json(http: httpx.AsyncClient, question: str, timeout_s: float) -> dict:
    """POST the question to `/v1/ask` with no session; the status, the headers and the body."""
    t0 = time.perf_counter()
    response = await http.post("/v1/ask", json={"question": question}, timeout=timeout_s)
    try:
        body = response.json()
    except ValueError:
        body = {"raw": response.text[:500]}
    return {
        "route": "POST /v1/ask",
        "question": question,
        "http_status": response.status_code,
        "x_cache": response.headers.get("X-Cache"),
        "trace_id": response.headers.get("X-Trace-Id"),
        "client": {"e2e_s": round(time.perf_counter() - t0, 4)},
        "body": body,
    }


def miss_first_problem(record: Mapping) -> str | None:
    """Why the first request cannot open the walkthrough, or None. It must reach the agent: an
    earlier answer to the same question (cached for [api] cache_ttl_s) would skip every layer
    after the cache."""
    if record.get("status") != "done":
        return f"the request ended {record.get('status')} ({record.get('error_code')})"
    if record.get("x_cache") != "miss":
        return (
            f"X-Cache is {record.get('x_cache')!r}, not 'miss': this question was answered "
            "without a session earlier, so its answer is cached ([api] cache_ttl_s). Change "
            "[walkthrough] pii_suffix, or wait until the entry expires"
        )
    return None


# --- a trace as the 13 steps of the diagram --------------------------------------------------


def spans_named(trace: Mapping, name: str) -> list[dict]:
    return [s for s in trace.get("spans") or [] if s["name"] == name]


def children(trace: Mapping, parent: Mapping, name: str) -> list[dict]:
    return [s for s in spans_named(trace, name) if s["parent"] == parent["id"]]


def seconds(value: float | None) -> str:
    """A duration as a reader takes it in: milliseconds under 0.1 s."""
    if value is None:
        return "-"
    return f"{value * 1000:.1f} ms" if value < 0.1 else f"{value:.2f} s"


def step_text(trace: Mapping, step: int, names: tuple[str, ...]) -> str:
    """What one step did in this trace, from its spans; NOT_RUN when it has none."""
    if step == 1:
        groups = ", ".join(trace.get("caller_groups") or []) or "none"
        return f"key `{trace.get('caller')}`, access groups: {groups}"
    found = {name: spans_named(trace, name) for name in names}
    if not any(found.values()):
        if step == 6:
            return f"{NOT_RUN}: no `session_id`, so no session to lock"
        if step == 13 and trace.get("trace_id"):
            return f"saved as `{trace['trace_id']}` (this path writes it with no span)"
        return NOT_RUN
    if step == 2:
        attrs = found["pii.mask"][0]["attrs"]
        kinds = ", ".join(f"{k} {v}" for k, v in sorted((attrs.get("kinds") or {}).items()))
        return f"{attrs.get('masked', 0)} value(s) masked" + (f" ({kinds})" if kinds else "")
    if step == 3:
        return f"admitted in {seconds(found['quota.admit'][0]['duration_s'])}"
    if step == 4:
        blocked = found["guardrails.input"][0]["attrs"].get("blocked")
        return "refused by code" if blocked else "passed (no attack rule matched)"
    if step == 5:
        attrs = found["cache.lookup"][0]["attrs"]
        source = (trace.get("cache") or {}).get("source_trace_id")
        return attrs.get("status", "?") + (f", the answer of trace `{source}`" if source else "")
    if step == 6:
        return f"waited {seconds(found['session.lock_wait'][0]['duration_s'])}"
    if step == 7:
        parts = []
        if found["memory.load"]:
            parts.append(f"memory loaded in {seconds(found['memory.load'][0]['duration_s'])}")
        if found["mcp.start"]:
            parts.append(f"MCP server started in {seconds(found['mcp.start'][0]['duration_s'])}")
        return "; ".join(parts)
    if step == 8:
        tools = []
        for s in found["tool"]:
            text = f"{s['attrs'].get('name')} {s['attrs'].get('status')} {seconds(s['duration_s'])}"
            rerank = children(trace, s, "search.rerank")
            if rerank:
                text += f" (rerank {seconds(rerank[0]['duration_s'])})"
            tools.append(text)
        return f"{len(tools)}: " + ", ".join(tools)
    if step == 9:
        calls = found["model.call"]
        roles: Counter = Counter()
        for call in calls:
            for attempt in children(trace, call, "model.attempt"):
                a = attempt["attrs"]
                ok = "ok" if attempt["status"] == "ok" else (a.get("error_status") or "failed")
                roles[f"{a.get('model')} ({a.get('role')}) {ok}"] += 1
        tokens = sum(
            (c["attrs"].get("prompt_tokens") or 0) + (c["attrs"].get("completion_tokens") or 0)
            for c in calls
        )
        cost = sum(c["attrs"].get("cost_usd") or 0.0 for c in calls)
        attempts = ", ".join(f"{k} x{v}" for k, v in roles.items())
        return f"{len(calls)} call(s), {tokens} tokens, ${cost:.5f}; attempts: {attempts}"
    if step == 10:
        citations = trace.get("citations")
        if not isinstance(citations, Mapping):  # a cached answer keeps the status only
            return f"`{citations}`"
        first = citations.get("first") or {}
        cited = sorted(set(first.get("chunks") or []) | set(first.get("records") or []))
        errors = len(first.get("errors") or [])
        repair = ", after one repair" if citations.get("final") else ""
        return f"`{citations.get('status')}`{repair}: cites {', '.join(cited) or 'nothing'}" + (
            f", {errors} error(s)" if errors else ""
        )
    if step == 11:
        output = (trace.get("guardrails") or {}).get("output") or {}
        reasons = ", ".join(output.get("reasons") or [])
        return (
            "withheld: " + reasons if output.get("blocked") else "passed (canary, markers, tickets)"
        )
    if step == 12:
        parts = []
        if found["quota.charge"]:
            parts.append("cost charged to the key and the guard")
        if found["cache.store"]:
            stored = found["cache.store"][0]["attrs"].get("stored")
            parts.append("stored in the cache" if stored else "not stored in the cache")
        return "; ".join(parts)
    return f"saved as `{trace.get('trace_id')}`"


def layer_steps(trace: Mapping) -> list[dict]:
    """The README diagram's 13 steps, each with what it did in this trace."""
    return [
        {"step": n, "what": what, "this_run": step_text(trace, n, names)}
        for n, what, names in STEPS
    ]


def steps_table(steps: list[dict]) -> list[str]:
    """The steps as the README table."""
    lines = ["| Step | Layer step | This request |", "|---|---|---|"]
    lines += [f"| {s['step']} | {s['what']} | {s['this_run']} |" for s in steps]
    return lines


# --- the metrics a request moved ------------------------------------------------------------

SKIPPED_SUFFIXES = ("_bucket", "_created")  # histogram buckets; the creation time of a series
SCRAPE_ROUTE = ("route", "/metrics")  # Prometheus scrapes /metrics every 15 s, and so do we


def moved(before_text: str, after_text: str) -> list[dict]:
    """Every series of `/metrics` whose value changed between two reads, sorted by name and
    labels: counters and histogram counts and sums as the change, gauges as before and after.
    Buckets, creation times and the requests to /metrics itself are left out."""
    before, after = series(before_text), series(after_text)
    out = []
    for (name, labels), value in sorted(after.items()):
        if name.endswith(SKIPPED_SUFFIXES) or SCRAPE_ROUTE in labels:
            continue
        old = before.get((name, labels), 0.0)
        if abs(value - old) < 1e-12:
            continue
        out.append(
            {
                "name": name,
                "labels": dict(labels),
                "before": old,
                "after": value,
                "change": value - old,
            }
        )
    return out


def moved_lines(rows: list[dict]) -> list[str]:
    """The changed series as text lines: `name{labels} +change`, or `before -> after` for the
    series whose name says they are a level, not a count (a gauge)."""
    lines = []
    for r in rows:
        labels = ",".join(f'{k}="{v}"' for k, v in r["labels"].items())
        name = r["name"] + (f"{{{labels}}}" if labels else "")
        if r["name"].endswith(("_total", "_count", "_sum")):
            lines.append(f"{name} +{fmt_number(r['change'])}")
        else:
            lines.append(f"{name} {fmt_number(r['before'])} -> {fmt_number(r['after'])}")
    return lines


def fmt_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.6f}".rstrip("0")


# --- personal data --------------------------------------------------------------------------


def string_paths(value: object, path: str = "$") -> Iterator[tuple[str, str]]:
    """Every string in a JSON value, with its path."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield from string_paths(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from string_paths(v, f"{path}[{i}]")


def pii_leaks(value: object, raw: str) -> list[str]:
    """The paths of the strings that hold the raw personal data. A trace or a reply must hold
    only its mask (S4-12); the record keeps the raw value only as the question that was sent."""
    return [p for p, text in string_paths(value) if raw in text]


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"

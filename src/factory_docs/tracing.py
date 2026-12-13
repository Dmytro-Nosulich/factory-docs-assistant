"""Timed spans for one service request, S4-16 (decision 36: our own JSON trace, no framework).

A span is one timed stage of a request: `{id, parent, name, start_s, duration_s, status,
attrs}`. start_s counts from the start of the request; parent is the span it ran inside, so a
search's embedding, vector and BM25 queries and rerank nest under the tool call that ran them.
status is ok, error (attrs name the exception) or cancelled; a span still running when the
request ends (a tool left running after its timeout) stays `open` with no duration.

`request_trace(trace_id)` starts the tracer of a request: the service's TraceIdMiddleware wraps
every HTTP request in it, and the worker each job question. `span(name, **attrs)` then records a
stage wherever it runs: in the routes, the agent loop, the tool registry and inside the
retriever. Two context variables carry the tracer and the open span, so asyncio tasks and
`asyncio.to_thread` see them; a sync tool on the registry's worker thread gets them through
`contextvars.copy_context` (tools.py).

**Without a tracer, `span` does nothing.** The CLI, `make eval-agent` and the stage 1-3 evals
start none, so their traces are byte for byte what they were (as for S4-12, the service only).

The trace file is saved during the request (`agent.save_trace` tells the tracer its path), and
some stages come after that: the cost charge, the cache write, the session write. So when the
request ends, `request_trace` writes the whole timing into the saved file once, with the
`trace_id` when the trace has none (the agent trace is named after it but does not hold it):
- `spans`: every span, ordered by start;
- `timing`: `e2e_s` (request start to response end), `spans_s` (the time the top-level spans
  cover) and `unaccounted_s` (the rest: authentication, body parsing, serialization);
- `stages`: count and total seconds per span name, for the S4-20 breakdown.

Spans hold numbers, statuses and IDs, never the question, a search query or document text.

S4-17: `request_trace(..., on_finish=...)` hands the finished trace to an observer, which is how
the service's Prometheus metrics (service.metrics) are counted: from the same record the trace
file holds, so a metric and a trace never disagree.
"""

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

log = logging.getLogger("factory_docs.tracing")

ROUND = 4  # decimals of seconds in the written trace (0.1 ms)


class Tracer:
    """The spans of one request. Spans are added from the event loop and from tool threads, so
    the list is guarded by a lock."""

    def __init__(self, trace_id: str, clock: Callable[[], float] = time.perf_counter):
        self.trace_id = trace_id
        self.clock = clock
        self.t0 = clock()
        self.spans: list[dict] = []
        self.saved_path: Path | None = None
        self._lock = threading.Lock()
        self._next_id = 0

    def open_span(self, name: str, parent: int | None, attrs: dict) -> dict:
        with self._lock:
            self._next_id += 1
            record = {
                "id": self._next_id,
                "parent": parent,
                "name": name,
                "start_s": self.clock() - self.t0,
                "duration_s": None,
                "status": "open",
                "attrs": dict(attrs),
            }
            self.spans.append(record)
            return record

    def summary(self, end: float | None = None) -> dict:
        """The `spans`, `timing` and `stages` blocks, as of `end` (default: now)."""
        e2e = (self.clock() if end is None else end) - self.t0
        with self._lock:
            spans = [dict(s, attrs=dict(s["attrs"])) for s in self.spans]
        spans.sort(key=lambda s: (s["start_s"], s["id"]))
        top = [
            (s["start_s"], s["start_s"] + s["duration_s"])
            for s in spans
            if s["parent"] is None and s["duration_s"] is not None
        ]
        covered = covered_s(top)
        stages: dict[str, dict] = {}
        for s in spans:
            if s["duration_s"] is None:
                continue
            stage = stages.setdefault(s["name"], {"count": 0, "total_s": 0.0})
            stage["count"] += 1
            stage["total_s"] += s["duration_s"]
        for s in spans:
            s["start_s"] = round(s["start_s"], ROUND)
            if s["duration_s"] is not None:
                s["duration_s"] = round(s["duration_s"], ROUND)
        return {
            "timing": {
                "e2e_s": round(e2e, ROUND),
                "spans_s": round(covered, ROUND),
                "unaccounted_s": round(max(0.0, e2e - covered), ROUND),
            },
            "stages": {
                name: {"count": v["count"], "total_s": round(v["total_s"], ROUND)}
                for name, v in stages.items()
            },
            "spans": spans,
        }

    def finish(self) -> dict:
        """Write the summary into the trace the request saved, and return that whole trace
        (S4-17: the metrics read it). With no saved trace, or when it cannot be read, only the
        summary and the trace ID are returned. A failure is logged, never raised: the answer has
        already gone to the client."""
        summary = self.summary()
        if self.saved_path is None:
            return {"trace_id": self.trace_id, **summary}
        try:
            trace = json.loads(self.saved_path.read_text(encoding="utf-8"))
            trace.setdefault("trace_id", self.trace_id)  # the agent trace has only its file name
            trace.update(summary)
            self.saved_path.write_text(
                json.dumps(trace, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        except (OSError, json.JSONDecodeError) as e:
            log.warning("spans not written to %s: %r", self.saved_path.name, e)
            return {"trace_id": self.trace_id, **summary}
        return trace


def covered_s(intervals: list[tuple[float, float]]) -> float:
    """The length of the union of the intervals: their sum when they do not overlap."""
    total, end = 0.0, None
    for start, stop in sorted(intervals):
        if end is None or start >= end:
            total += stop - start
            end = stop
        elif stop > end:
            total += stop - end
            end = stop
    return total


_tracer: ContextVar[Tracer | None] = ContextVar("factory_docs_tracer", default=None)
_parent: ContextVar[int | None] = ContextVar("factory_docs_span", default=None)


def current() -> Tracer | None:
    return _tracer.get()


def current_trace_id() -> str | None:
    """The trace ID of the request this code runs in, for the JSON logs (factory_docs.logs)."""
    tracer = _tracer.get()
    return tracer.trace_id if tracer is not None else None


def saved(path: Path) -> None:
    """The request's trace was saved at `path` (agent.save_trace); no-op without a tracer."""
    tracer = _tracer.get()
    if tracer is not None:
        tracer.saved_path = path


class Span:
    """What `span` yields: `set(**attrs)` adds attributes once the work is done (tokens, cost,
    hits). The span of a request with no tracer has no record and ignores them."""

    def __init__(self, record: dict | None):
        self.record = record

    def set(self, **attrs: object) -> None:
        if self.record is not None:
            self.record["attrs"].update(attrs)


NO_SPAN = Span(None)


@contextmanager
def span(name: str, /, **attrs: object) -> Iterator[Span]:
    """Time the block as a span named `name`, inside the span open around it."""
    tracer = _tracer.get()
    if tracer is None:
        yield NO_SPAN
        return
    record = tracer.open_span(name, _parent.get(), attrs)
    token = _parent.set(record["id"])
    start = tracer.clock()
    status = "ok"
    try:
        yield Span(record)
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except BaseException as e:
        status = "error"
        record["attrs"]["error"] = type(e).__name__
        error_status = getattr(e, "status", None)
        if isinstance(error_status, int):
            record["attrs"]["error_status"] = error_status
        raise
    finally:
        record["duration_s"] = tracer.clock() - start
        record["status"] = status
        try:
            _parent.reset(token)
        except ValueError:  # exited in another context than it was entered in
            _parent.set(record["parent"])


@contextmanager
def request_trace(
    trace_id: str,
    clock: Callable[[], float] = time.perf_counter,
    on_finish: Callable[[dict], None] | None = None,
) -> Iterator[Tracer]:
    """The tracer of one request; on exit (a cancel included) the spans go into its trace.
    on_finish (S4-17): called with the finished trace (`Tracer.finish`), so the service's
    metrics are read from the same record the trace file holds. Its failure is logged only."""
    tracer = Tracer(trace_id, clock)
    tracer_token = _tracer.set(tracer)
    parent_token = _parent.set(None)
    try:
        yield tracer
    finally:
        _parent.reset(parent_token)
        _tracer.reset(tracer_token)
        trace = tracer.finish()
        if on_finish is not None:
            try:
                on_finish(trace)
            except Exception as e:  # metrics must never break a request
                log.warning("trace observer failed, trace_id=%s: %r", trace_id, e)


SHOWN_ATTRS = (  # the span attributes `waterfall` prints, in this order
    "step",
    "kind",
    "name",
    "role",
    "model",
    "status",
    "attempts",
    "prompt_tokens",
    "completion_tokens",
    "cost_usd",
    "ttft_s",
    "k",
    "hits",
    "candidates",
    "flagged",
    "blocked",
    "masked",
    "stored",
    "reason",
    "error",
    "error_status",
)


def waterfall(trace: dict) -> list[str]:
    """A saved trace's spans as text lines (`make trace-spans`): start and duration in seconds,
    the name indented by depth, the main attributes, then the timing and the stage totals."""
    spans = trace.get("spans") or []
    timing = trace.get("timing") or {}
    depth: dict[int, int] = {}
    lines = [f"trace {trace.get('trace_id')} ({trace.get('kind')})", "   start    dur(s)  span"]
    for s in spans:
        depth[s["id"]] = depth.get(s["parent"], -1) + 1 if s["parent"] is not None else 0
        duration = "open" if s["duration_s"] is None else f"{s['duration_s']:.4f}"
        attrs = " ".join(
            f"{key}={shown_value(s['attrs'][key])}"
            for key in SHOWN_ATTRS
            if s["attrs"].get(key) is not None
        )
        status = "" if s["status"] == "ok" else f" [{s['status']}]"
        name = "  " * depth[s["id"]] + s["name"]
        lines.append(f"{s['start_s']:8.4f}  {duration:>8}  {name}{status}  {attrs}".rstrip())
    if timing:
        lines.append(
            f"end-to-end {timing['e2e_s']:.4f} s = top-level spans {timing['spans_s']:.4f} s "
            f"+ unaccounted {timing['unaccounted_s']:.4f} s"
        )
    stages = trace.get("stages") or {}
    if stages:
        lines.append("stages (count, total s):")
        for name, stage in sorted(stages.items(), key=lambda item: -item[1]["total_s"]):
            lines.append(f"  {name:<20} {stage['count']:>3}  {stage['total_s']:.4f}")
    return lines


def shown_value(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".") if value else "0"
    return str(value)

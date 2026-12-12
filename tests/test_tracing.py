"""Spans of one request (S4-16, factory_docs.tracing) and the JSON logs (factory_docs.logs).

No network, no model call. The clock is real where a test needs time to pass, and a fake one
where exact numbers are checked.
"""

import asyncio
import contextvars
import json
import logging
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from factory_docs import tracing
from factory_docs.config import ROOT
from factory_docs.logs import LOGGING_CONFIG, JsonFormatter
from factory_docs.tracing import covered_s, request_trace, span, waterfall


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def by_name(tracer) -> dict[str, dict]:
    return {s["name"]: s for s in tracer.spans}


# spans


def test_spans_nest_under_the_span_open_around_them_with_their_times():
    clock = FakeClock()
    with request_trace("t" * 32, clock) as tracer:
        clock.tick(0.5)
        with span("agent"):
            clock.tick(0.25)
            with span("model.call", step=1) as call:
                clock.tick(1.0)
                call.set(prompt_tokens=10)
            with span("tool", name="search_corpus"):
                clock.tick(0.5)
        clock.tick(0.25)
    spans = by_name(tracer)
    agent, model, tool = spans["agent"], spans["model.call"], spans["tool"]
    assert agent["parent"] is None
    assert model["parent"] == agent["id"] and tool["parent"] == agent["id"]
    assert agent["start_s"] == pytest.approx(0.5) and agent["duration_s"] == pytest.approx(1.75)
    assert model["start_s"] == pytest.approx(0.75) and model["duration_s"] == pytest.approx(1.0)
    assert model["attrs"] == {"step": 1, "prompt_tokens": 10}
    assert tool["attrs"] == {"name": "search_corpus"}  # `name` is an attribute, not the span's
    assert all(s["status"] == "ok" for s in tracer.spans)


def test_without_a_tracer_a_span_records_nothing():
    """The CLI and the evals start no tracer, so their traces stay as they were."""
    assert tracing.current() is None
    with span("model.call", step=1) as call:
        call.set(cost_usd=1.0)  # ignored
    assert call is tracing.NO_SPAN
    assert tracing.current_trace_id() is None


def test_an_error_and_a_cancel_are_recorded_and_raised():
    class Failed(Exception):
        status = 503

    async def cancelled():
        with span("model.call"):
            await asyncio.sleep(10)

    async def main(tracer):
        task = asyncio.create_task(cancelled())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with request_trace("t" * 32) as tracer:
        with pytest.raises(Failed), span("model.attempt"):
            raise Failed("HTTP 503")
        asyncio.run(main(tracer))
    spans = by_name(tracer)
    assert spans["model.attempt"]["status"] == "error"
    assert spans["model.attempt"]["attrs"] == {"error": "Failed", "error_status": 503}
    assert spans["model.call"]["status"] == "cancelled"


def test_a_task_and_a_thread_with_a_copied_context_nest_under_the_open_span():
    """asyncio tasks copy the context; the tool registry copies it for its worker thread."""

    def in_thread():
        with span("search.rerank"):
            pass

    async def in_task():
        with span("cache.lookup"):
            pass

    with request_trace("t" * 32) as tracer:
        with span("tool"):
            context = contextvars.copy_context()
            with ThreadPoolExecutor(1) as pool:
                pool.submit(context.run, in_thread).result()
                pool.submit(in_thread).result()  # no copy: no tracer in that thread
        with span("agent"):
            asyncio.run(in_task())
    spans = by_name(tracer)
    assert [s["name"] for s in tracer.spans].count("search.rerank") == 1
    assert spans["search.rerank"]["parent"] == spans["tool"]["id"]
    assert spans["cache.lookup"]["parent"] == spans["agent"]["id"]


def test_requests_in_parallel_tasks_keep_their_own_tracers():
    async def one(trace_id: str, delay: float):
        with request_trace(trace_id) as tracer:
            with span("agent"):
                await asyncio.sleep(delay)
                with span("model.call"):
                    await asyncio.sleep(delay)
        return tracer

    async def main():
        return await asyncio.gather(one("a" * 32, 0.02), one("b" * 32, 0.01))

    first, second = asyncio.run(main())
    for tracer in (first, second):
        spans = by_name(tracer)
        assert len(tracer.spans) == 2
        assert spans["model.call"]["parent"] == spans["agent"]["id"]


# the summary written into the trace


def test_the_summary_has_the_timing_and_the_totals_per_stage():
    clock = FakeClock()
    with request_trace("t" * 32, clock) as tracer:
        with span("cache.lookup"):
            clock.tick(0.1)
        with span("agent"):
            for _ in range(2):
                with span("model.call"):
                    clock.tick(1.0)
        clock.tick(0.4)  # serialization: not in a span
        summary = tracer.summary()
    assert summary["timing"] == {"e2e_s": 2.5, "spans_s": 2.1, "unaccounted_s": 0.4}
    assert summary["stages"]["model.call"] == {"count": 2, "total_s": 2.0}
    assert summary["stages"]["agent"] == {"count": 1, "total_s": 2.0}
    assert [s["name"] for s in summary["spans"]] == [
        "cache.lookup",
        "agent",
        "model.call",
        "model.call",
    ]


def test_a_span_still_open_at_the_end_is_kept_without_a_duration():
    clock = FakeClock()
    with request_trace("t" * 32, clock) as tracer:
        record = tracer.open_span("tool", None, {})  # a tool left running after its timeout
        clock.tick(1.0)
        summary = tracer.summary()
    assert record["status"] == "open"
    assert summary["spans"][0]["duration_s"] is None
    assert summary["timing"]["spans_s"] == 0.0 and "tool" not in summary["stages"]


def test_covered_time_counts_overlap_once():
    assert covered_s([]) == 0.0
    assert covered_s([(0.0, 1.0), (1.0, 2.0)]) == pytest.approx(2.0)
    assert covered_s([(0.0, 1.0), (0.5, 1.5), (3.0, 4.0)]) == pytest.approx(2.5)
    assert covered_s([(0.0, 3.0), (1.0, 2.0)]) == pytest.approx(3.0)


def test_the_spans_are_written_into_the_saved_trace_when_the_request_ends(tmp_path):
    path = tmp_path / "trace.json"
    with request_trace("t" * 32) as tracer:
        with span("agent"):
            path.write_text(json.dumps({"kind": "agent_trace"}), encoding="utf-8")
            tracing.saved(path)
        with span("quota.charge"):  # after the save: still in the file
            pass
    trace = json.loads(path.read_text(encoding="utf-8"))
    assert trace["kind"] == "agent_trace" and trace["trace_id"] == "t" * 32
    assert [s["name"] for s in trace["spans"]] == ["agent", "quota.charge"]
    assert trace["timing"]["e2e_s"] >= trace["timing"]["spans_s"]
    assert tracer.saved_path == path


def test_a_request_that_saved_nothing_writes_nothing_and_a_bad_file_is_only_logged(
    tmp_path, caplog
):
    with request_trace("t" * 32):
        with span("guardrails.input"):
            pass
    assert list(tmp_path.iterdir()) == []

    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    with request_trace("t" * 32):
        tracing.saved(path)
    assert path.read_text(encoding="utf-8") == "{not json"
    assert "spans not written" in caplog.text


def test_the_waterfall_indents_children_and_ends_with_the_timing():
    clock = FakeClock()
    with request_trace("f" * 32, clock) as tracer:
        with span("agent"):
            with span("model.call", step=1, kind="tool_step") as call:
                clock.tick(1.25)
                call.set(cost_usd=0.00042, ttft_s=None)
        clock.tick(0.05)
    trace = {"trace_id": "f" * 32, "kind": "agent_trace", **tracer.summary()}
    lines = waterfall(trace)
    assert lines[0] == f"trace {'f' * 32} (agent_trace)"
    assert lines[2] == "  0.0000    1.2500  agent"
    assert lines[3] == "  0.0000    1.2500    model.call  step=1 kind=tool_step cost_usd=0.00042"
    assert lines[4] == ("end-to-end 1.3000 s = top-level spans 1.2500 s + unaccounted 0.0500 s")
    assert "  model.call             1  1.2500" in lines


# JSON logs


def log_record(message: str, exc: bool = False) -> logging.LogRecord:
    exc_info = None
    if exc:
        try:
            raise ValueError("boom")
        except ValueError:
            exc_info = sys.exc_info()
    return logging.LogRecord(
        "factory_docs.service", logging.WARNING, __file__, 1, message, (), exc_info
    )


def test_a_log_line_is_json_with_the_trace_id_of_its_request():
    formatter = JsonFormatter()
    with request_trace("c" * 32):
        inside = json.loads(formatter.format(log_record("model fallback")))
    outside = json.loads(formatter.format(log_record("job done", exc=True)))
    assert inside["trace_id"] == "c" * 32 and inside["message"] == "model fallback"
    assert inside["level"] == "WARNING" and inside["logger"] == "factory_docs.service"
    assert inside["time"].endswith("+00:00")
    assert outside["trace_id"] is None and "ValueError: boom" in outside["exc"]


def test_logging_json_makes_json_lines_with_the_trace_id_at_info(tmp_path):
    """The config `make serve`, the image and the worker use, applied in a fresh process."""
    code = (
        "import logging\n"
        "from factory_docs.logs import configure\n"
        "from factory_docs.tracing import request_trace\n"
        "configure()\n"
        "with request_trace('d' * 32):\n"
        "    logging.getLogger('factory_docs.service').info('answer not cached')\n"
        "logging.getLogger('uvicorn.access').info('GET /healthz 200')\n"
        "logging.getLogger('httpx').info('HTTP Request: POST https://x')\n"  # below WARNING
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, check=True
    )
    lines = [json.loads(line) for line in result.stderr.splitlines()]
    assert [(line["logger"], line["trace_id"]) for line in lines] == [
        ("factory_docs.service", "d" * 32),
        ("uvicorn.access", None),
    ]


def test_the_api_and_the_worker_start_with_the_json_log_config():
    assert json.loads(LOGGING_CONFIG.read_text(encoding="utf-8"))["version"] == 1
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    serve = makefile.split("\nserve:\n", 1)[1].split("\n\n", 1)[0]
    assert "--log-config logging.json" in serve
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert '"--log-config", "logging.json"]' in dockerfile
    assert "COPY config.toml logging.json ./" in dockerfile
    worker = (ROOT / "src" / "factory_docs" / "worker.py").read_text(encoding="utf-8")
    assert "configure_logging()" in worker and "basicConfig" not in worker

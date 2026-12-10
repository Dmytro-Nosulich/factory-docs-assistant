"""The async agent core (S4-04): concurrent requests, the loop's events, and the registry's three
ways to run a handler. Scripted model turns and toy tools; no index and no model calls."""

import asyncio
import threading
import time

import anyio
import pytest
from agent_helpers import PROMPT, ScriptedClient, text_turn, tool_turn
from pydantic import BaseModel, ConfigDict, Field

from factory_docs.agent import AgentEvent, Limits, Prices, run_agent
from factory_docs.faults import parse_faults, with_faults
from factory_docs.models import ModelCallError, ToolCall
from factory_docs.tools import ServiceUnavailable, Tool, ToolRegistry, load_tool_description

pytestmark = pytest.mark.anyio

PRICES = Prices(0.10, 0.50)
WIDE = Limits(max_steps=10, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)
MODEL_S = 0.2  # each scripted model call
TOOL_S = 0.05  # each toy tool call, on the request's worker thread


class QueryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)


class Hits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hits: list[dict]


@pytest.fixture
def describe(tmp_path):
    def describe(name: str):
        text = f"## description\nTool {name}.\n\n## arguments\n- query: What to look for.\n"
        (tmp_path / f"{name}_v1.md").write_text(text, encoding="utf-8")
        return load_tool_description(name, "v1", tmp_path)

    return describe


def hits(query: str) -> Hits:
    return Hits(hits=[{"chunk_id": "D001-s-0001", "text": f"about {query}"}])


def search_tool(describe, handler=None, **flags) -> Tool:
    def search(args: QueryArgs) -> Hits:
        time.sleep(TOOL_S)  # blocking work, as the real search is
        return hits(args.query)

    return Tool("search", QueryArgs, handler or search, describe("search"), Hits, **flags)


def search_call(n: int = 1) -> ToolCall:
    return ToolCall(id=f"c{n}", name="search", arguments='{"query": "flash point"}')


def slow_client() -> ScriptedClient:
    """One tool step, then the answer; every call takes MODEL_S."""
    return ScriptedClient([tool_turn(search_call()), text_turn("Done.")], delay_s=MODEL_S)


async def one_request(describe) -> str:
    with ToolRegistry([search_tool(describe, safe=True)], timeout_s=5) as registry:
        run = await run_agent("Q?", slow_client(), registry, PROMPT, WIDE, PRICES)
    return run.stop_reason


# --- concurrency (the S4-04 done-when) ---


async def test_ten_concurrent_requests_take_about_the_time_of_one(describe):
    """Each request makes two slow model calls and one blocking tool call. Run one after the
    other, ten would take about ten times one request; on one event loop they overlap."""
    start = time.monotonic()
    assert await one_request(describe) == "answered"
    one = time.monotonic() - start

    stops: list[str] = []

    async def request() -> None:
        stops.append(await one_request(describe))

    start = time.monotonic()
    async with anyio.create_task_group() as group:
        for _ in range(10):
            group.start_soon(request)
    ten = time.monotonic() - start

    assert stops == ["answered"] * 10
    assert one >= 2 * MODEL_S + TOOL_S
    assert ten < 2 * one, f"10 concurrent requests took {ten:.2f} s, one took {one:.2f} s"


# --- events ---


async def test_events_report_steps_tools_and_streamed_tokens(describe):
    events: list[AgentEvent] = []

    async def on_event(event: AgentEvent) -> None:
        events.append(event)

    client = ScriptedClient([tool_turn(search_call()), text_turn("The flash point is 12 °C.")])
    with ToolRegistry([search_tool(describe, safe=True)], timeout_s=5) as registry:
        run = await run_agent("Q?", client, registry, PROMPT, WIDE, PRICES, on_event=on_event)

    assert [(e.kind, e.step) for e in events[:5]] == [
        ("step", 1),
        ("usage", 1),
        ("tool", 1),
        ("step", 2),
        ("token", 2),
    ]
    assert events[-1].kind == "usage" and events[-1].step == 2
    assert events[0].data == {"kind": "tool_step"}
    tool = events[2].data
    assert (tool["name"], tool["status"]) == ("search", "ok") and tool["duration_s"] >= 0
    assert "content" not in tool  # no document text in an event
    tokens = [e for e in events if e.kind == "token"]
    assert len(tokens) > 1 and {e.data["kind"] for e in tokens} == {"tool_step"}
    assert "".join(e.data["text"] for e in tokens) == run.answer
    assert client.streams == [True, True]
    assert run.trace["steps"][1]["call"]["content"] == run.answer


async def test_usage_events_carry_the_tokens_and_cost_of_each_model_call(describe):
    events: list[AgentEvent] = []

    async def on_event(event: AgentEvent) -> None:
        events.append(event)

    client = ScriptedClient(
        [tool_turn(search_call(), cost_usd=0.002), text_turn("Done.", cost_usd=0.003)]
    )
    with ToolRegistry([search_tool(describe, safe=True)], timeout_s=5) as registry:
        run = await run_agent("Q?", client, registry, PROMPT, WIDE, PRICES, on_event=on_event)

    usage = [e for e in events if e.kind == "usage"]
    calls = [s["call"] for s in run.trace["steps"]]
    assert [e.step for e in usage] == [1, 2]
    assert [e.data["kind"] for e in usage] == ["tool_step", "tool_step"]
    assert [e.data["cost_usd"] for e in usage] == pytest.approx([0.002, 0.003])
    assert sum(e.data["tokens"] for e in usage) == run.tokens
    assert sum(e.data["cost_usd"] for e in usage) == pytest.approx(run.cost_usd)
    assert [e.data["tokens"] for e in usage] == [
        c["prompt_tokens"] + c["completion_tokens"] for c in calls
    ]


async def test_a_model_call_that_fails_sends_no_usage_event(describe):
    events: list[AgentEvent] = []

    async def on_event(event: AgentEvent) -> None:
        events.append(event)

    client = ScriptedClient([ModelCallError("HTTP 503", 503, 3)])
    with ToolRegistry([search_tool(describe, safe=True)], timeout_s=5) as registry:
        run = await run_agent("Q?", client, registry, PROMPT, WIDE, PRICES, on_event=on_event)
    assert run.stop_reason == "model_error"
    assert [e.kind for e in events] == ["step"]


async def test_without_on_event_the_reply_is_not_streamed(describe):
    client = ScriptedClient([tool_turn(search_call()), text_turn("Done.")])
    with ToolRegistry([search_tool(describe, safe=True)], timeout_s=5) as registry:
        await run_agent("Q?", client, registry, PROMPT, WIDE, PRICES)
    assert client.streams == [False, False]


async def test_a_repair_call_is_its_own_step_and_its_tokens_say_so(describe):
    """Tokens are provisional: the first answer's citation fails the check, and the repair
    replaces it. The final answer is AgentRun.answer, not every token joined."""
    events: list[AgentEvent] = []

    async def on_event(event: AgentEvent) -> None:
        events.append(event)

    bad = 'Flash point 12 °C [D999-s-0001 "not seen"].'
    good = 'Flash point 12 °C [D001-s-0001 "about flash point"].'
    client = ScriptedClient([tool_turn(search_call()), text_turn(bad), text_turn(good)])
    with ToolRegistry([search_tool(describe, safe=True)], timeout_s=5) as registry:
        run = await run_agent("Q?", client, registry, PROMPT, WIDE, PRICES, on_event=on_event)

    assert run.citations == "repaired" and run.answer == good
    steps = [(e.step, e.data["kind"]) for e in events if e.kind == "step"]
    assert steps == [(1, "tool_step"), (2, "tool_step"), (3, "repair")]
    by_kind: dict[str, str] = {}
    for e in events:
        if e.kind == "token":
            by_kind[e.data["kind"]] = by_kind.get(e.data["kind"], "") + e.data["text"]
    assert by_kind == {"tool_step": bad, "repair": good}


# --- the registry's three ways to run a handler ---


async def test_an_async_handler_is_awaited_and_cancelled_on_timeout(describe):
    finished = []

    async def slow(args: QueryArgs) -> Hits:
        await asyncio.sleep(1.0)
        finished.append(args.query)
        return hits(args.query)

    with ToolRegistry([search_tool(describe, slow, safe=True)], timeout_s=0.1) as registry:
        start = time.monotonic()
        result = await registry.run(search_call())
        elapsed = time.monotonic() - start
    await asyncio.sleep(1.1)
    assert result.status == "timeout" and elapsed < 0.5
    assert finished == []  # really cancelled, unlike a thread


async def test_an_async_handler_runs_on_the_event_loop_thread(describe):
    threads = []

    async def search(args: QueryArgs) -> Hits:
        threads.append(threading.current_thread().name)
        return hits(args.query)

    with ToolRegistry([search_tool(describe, search, safe=True)], timeout_s=5) as registry:
        result = await registry.run(search_call())
    assert result.status == "ok" and threads == [threading.current_thread().name]


async def test_a_sync_handler_runs_on_the_worker_and_leaves_the_loop_free(describe):
    """While a blocking tool runs, the event loop keeps serving other work."""
    threads, ticks = [], []

    def search(args: QueryArgs) -> Hits:
        threads.append(threading.current_thread().name)
        time.sleep(0.3)
        return hits(args.query)

    async def ticker() -> None:
        for _ in range(5):
            await asyncio.sleep(0.02)
            ticks.append(time.monotonic())

    with ToolRegistry([search_tool(describe, search, safe=True)], timeout_s=5) as registry:
        start = time.monotonic()
        result, _ = await asyncio.gather(registry.run(search_call()), ticker())
    assert result.status == "ok" and threads[0].startswith("tool")
    assert len(ticks) == 5 and ticks[-1] - start < 0.25  # not held up by the 0.3 s tool


async def test_a_fault_on_an_async_handler_recovers_after_one_retry(describe):
    """FAULTS reach the MCP tools, whose handlers are async (S4-04)."""
    calls = []

    async def search(args: QueryArgs) -> Hits:
        calls.append(args.query)
        return hits(args.query)

    tools = with_faults([search_tool(describe, search, safe=True)], parse_faults("503:1"))
    with ToolRegistry(tools, timeout_s=5, max_retries=2, backoff_s=0) as registry:
        result = await registry.run(search_call())
    assert result.status == "ok"
    assert [a["error"] for a in result.attempts] == ["HTTP 503", None]
    assert calls == ["flash point"]  # the failed attempt never reached the service


class Doc(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_id: str
    text: str


async def test_lost_and_schema_faults_on_an_async_handler_run_the_real_call(describe):
    calls = []

    async def lookup(args: QueryArgs) -> Doc:
        calls.append(args.query)
        return Doc(doc_id="D001", text=f"about {args.query}")

    for faults, status in (("lost", "unavailable"), ("schema", "bad_response")):
        calls.clear()
        tool = Tool("search", QueryArgs, lookup, describe("search"), Doc, safe=False)
        with ToolRegistry(with_faults([tool], parse_faults(faults)), timeout_s=5) as registry:
            result = await registry.run(search_call())
        assert result.status == status and calls == ["flash point"], faults


async def test_an_async_service_failure_is_retried_like_a_sync_one(describe):
    attempts = []

    async def search(args: QueryArgs) -> Hits:
        attempts.append(1)
        raise ServiceUnavailable("429")

    tool = search_tool(describe, search, safe=True)
    with ToolRegistry([tool], timeout_s=5, max_retries=2, backoff_s=0) as registry:
        result = await registry.run(search_call())
    assert result.status == "unavailable" and len(attempts) == 3

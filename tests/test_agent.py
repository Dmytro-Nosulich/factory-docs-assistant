"""The agent loop (S3-04): every stop reason, the wrap-up call, the partial result built by code,
the trace and the stage 3 guard. Scripted model turns, toy tools and a fake clock; no index and
no model calls."""

import json
import threading

import pytest
from agent_helpers import PROMPT, ScriptedClient, text_turn, tool_turn
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from factory_docs.agent import (
    AgentBudgetExceeded,
    Limits,
    Prices,
    check_agent_budget,
    estimate,
    partial_from_code,
    run_agent,
    save_trace,
    spent_on_agent,
    trace_header,
)
from factory_docs.config import CONFIG, load_config
from factory_docs.models import ModelCallError, ToolCall
from factory_docs.tools import Tool, ToolRegistry, load_tool_description

PRICES = Prices(0.10, 0.50)  # Haiku 5.5
WIDE = Limits(max_steps=10, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)


class QueryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)


class Hits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hits: list[dict]


@pytest.fixture
def release():
    event = threading.Event()
    yield event
    event.set()


def describe(name, tmp_path):
    return load_tool_description(name, "v1", tmp_path)


@pytest.fixture
def registry(tmp_path, release):
    for name in ("search", "slow"):
        text = f"## description\nTool {name}.\n\n## arguments\n- query: What to look for.\n"
        (tmp_path / f"{name}_v1.md").write_text(text, encoding="utf-8")

    def search(args: QueryArgs) -> Hits:
        return Hits(hits=[{"chunk_id": "D001-s-0001", "text": f"about {args.query}"}])

    def slow(args: QueryArgs) -> Hits:
        release.wait(5)
        return Hits(hits=[])

    tools = [
        Tool("search", QueryArgs, search, describe("search", tmp_path), Hits, safe=True),
        Tool("slow", QueryArgs, slow, describe("slow", tmp_path), Hits, safe=True),
    ]
    registry = ToolRegistry(tools, timeout_s=5)
    yield registry
    registry.close()


def search_call(n: int, name: str = "search", arguments: str = '{"query": "flash point"}'):
    return ToolCall(id=f"c{n}", name=name, arguments=arguments)


class SearchesForever:
    """The 'check all documents' model: it asks for another search on every turn, and answers
    only when tools are switched off (the wrap-up call)."""

    def __init__(self, wrap_up_text: str | None = "Partial: D001 checked, the rest not.", **usage):
        self.wrap_up_text = wrap_up_text
        self.usage = usage
        self.seen: list[list[dict]] = []
        self.tool_choices: list = []

    async def chat_with_tools(self, messages, tools, tool_choice="auto"):
        self.seen.append([dict(m) for m in messages])
        self.tool_choices.append(tool_choice)
        if tool_choice == "none":
            return text_turn(self.wrap_up_text, **self.usage)
        return tool_turn(search_call(len(self.seen)), **self.usage)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Ticking(SearchesForever):
    """SearchesForever where every model call takes `seconds` on the fake clock."""

    def __init__(self, clock: FakeClock, seconds: float, **kwargs):
        super().__init__(**kwargs)
        self.clock, self.seconds = clock, seconds

    async def chat_with_tools(self, messages, tools, tool_choice="auto"):
        self.clock.now += self.seconds
        return await super().chat_with_tools(messages, tools, tool_choice)


# --- answered ---


@pytest.mark.anyio
async def test_a_question_that_needs_no_tool_is_answered_in_one_call(registry):
    client = ScriptedClient([text_turn("Hello! Ask me about the documents.")])
    run = await run_agent("Hi", client, registry, PROMPT, WIDE, PRICES)
    assert run.answer == "Hello! Ask me about the documents."
    assert (run.stop_reason, run.partial, run.model_calls) == ("answered", False, 1)
    assert client.tool_choices == ["auto"]
    assert client.seen[0][0] == {"role": "system", "content": "You are a test agent."}
    assert client.seen[0][1] == {"role": "user", "content": "Hi"}
    assert run.trace["totals"]["tool_calls"] == 0


@pytest.mark.anyio
async def test_tool_results_go_back_to_the_model_in_order(registry):
    client = ScriptedClient(
        [
            tool_turn(search_call(1)),
            text_turn('Flash point 23 °C [D001-s-0001 "about flash point"].'),
        ]
    )
    run = await run_agent("Flash point?", client, registry, PROMPT, WIDE, PRICES)
    assert run.stop_reason == "answered" and run.model_calls == 2
    assert run.citations == "ok"
    second = client.seen[1]
    assert second[-2]["tool_calls"][0]["id"] == "c1"
    assert second[-1]["role"] == "tool" and second[-1]["tool_call_id"] == "c1"
    assert json.loads(second[-1]["content"])["hits"][0]["chunk_id"] == "D001-s-0001"


# --- Done when: "check all documents" stops on a limit with a partial result ---


@pytest.mark.anyio
async def test_check_all_documents_stops_at_the_step_limit_with_a_wrap_up_answer(registry):
    client = SearchesForever()
    limits = Limits(max_steps=4, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)
    run = await run_agent(
        "Check every SDS and list each flash point.", client, registry, PROMPT, limits, PRICES
    )

    assert run.stop_reason == "max_steps" and run.partial
    assert run.answer == "Partial: D001 checked, the rest not."
    assert run.model_calls == 4  # 3 tool steps + the wrap-up, never more than max_steps
    assert client.tool_choices == ["auto", "auto", "auto", "none"]
    note = client.seen[-1][-1]
    assert note["role"] == "user" and "the step limit of 4 model calls" in note["content"]
    assert "Do not call any more tools" in note["content"]

    trace = run.trace
    assert trace["stop_reason"] == "max_steps" and trace["partial"] and trace["wrap_up"]
    assert [s["kind"] for s in trace["steps"]] == ["tool_step"] * 3 + ["wrap_up"]
    assert trace["totals"]["tool_calls"] == 3
    assert trace["answer"] == run.answer


@pytest.mark.anyio
async def test_check_all_documents_stops_on_the_token_budget(registry):
    client = SearchesForever(prompt_tokens=3000, completion_tokens=100)
    limits = Limits(max_steps=10, max_tokens=10_000, max_usd=1.0, request_timeout_s=600)
    run = await run_agent("Check every SDS.", client, registry, PROMPT, limits, PRICES)
    # after one call 3100 tokens are used; the next call (~4100) and a wrap-up would not fit
    assert run.stop_reason == "max_tokens" and run.partial and run.trace["wrap_up"]
    assert client.tool_choices == ["auto", "none"]
    assert run.tokens == 6200 <= limits.max_tokens
    assert "the token budget of 10000 tokens" in client.seen[-1][-1]["content"]


@pytest.mark.anyio
async def test_check_all_documents_stops_on_the_cost_budget(registry):
    # no reported cost: the price list counts, 1100 tokens x $10 per 1M = $0.011 per call
    client = SearchesForever(prompt_tokens=1000, completion_tokens=100, cost_usd=None)
    limits = Limits(max_steps=10, max_tokens=1_000_000, max_usd=0.04, request_timeout_s=600)
    run = await run_agent("Check every SDS.", client, registry, PROMPT, limits, Prices(10.0, 10.0))
    assert run.stop_reason == "max_usd" and run.trace["wrap_up"]
    assert client.tool_choices == ["auto", "none"]
    assert run.cost_usd == pytest.approx(0.022) and run.cost_usd <= limits.max_usd
    assert run.trace["steps"][0]["call"]["cost_usd_counted"] == pytest.approx(0.011)


@pytest.mark.anyio
async def test_when_even_the_wrap_up_does_not_fit_the_partial_result_is_built_by_code(registry):
    client = SearchesForever(prompt_tokens=9000, completion_tokens=100)
    limits = Limits(max_steps=10, max_tokens=10_000, max_usd=1.0, request_timeout_s=600)
    run = await run_agent("Check every SDS.", client, registry, PROMPT, limits, PRICES)
    assert run.stop_reason == "max_tokens" and run.partial
    assert client.tool_choices == ["auto"]  # no wrap-up call
    assert not run.trace["wrap_up"]
    assert run.trace["steps"][-1]["skipped"] == "the wrap-up call would not fit: max_tokens"
    assert run.answer.splitlines() == [
        "Stopped early: the token budget of 10000 tokens. The model did not write an answer.",
        "Tools run: search x1 (1 ok).",
        "Documents seen: D001.",
        "Chunks seen: D001-s-0001.",
    ]


@pytest.mark.anyio
async def test_an_empty_wrap_up_reply_falls_back_to_the_partial_result_built_by_code(registry):
    client = SearchesForever(wrap_up_text="")
    limits = Limits(max_steps=2, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)
    run = await run_agent("Check every SDS.", client, registry, PROMPT, limits, PRICES)
    assert run.stop_reason == "max_steps" and not run.trace["wrap_up"]
    assert run.answer.startswith("Stopped early: the step limit of 2 model calls.")


# --- request timeout ---


@pytest.mark.anyio
async def test_the_request_timeout_stops_the_loop(registry):
    clock = FakeClock()
    client = Ticking(clock, seconds=100)
    limits = Limits(max_steps=10, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=150)
    run = await run_agent("Check every SDS.", client, registry, PROMPT, limits, PRICES, clock=clock)
    # calls at 0 and 100 s; at 200 s the time is up, so no new step and no wrap-up call
    assert run.stop_reason == "request_timeout" and run.partial
    assert client.tool_choices == ["auto", "auto"]
    assert run.trace["steps"][-1]["skipped"] == "the wrap-up call would not fit: request_timeout"
    assert run.answer.startswith("Stopped early: the time limit of 150 s.")
    assert run.elapsed_s == 200  # the overrun by one call is visible in the trace


@pytest.mark.anyio
async def test_a_tool_call_never_waits_longer_than_the_time_left(registry):
    clock = FakeClock()

    def at_9_8_seconds(n):
        clock.now = 9.8
        return tool_turn(search_call(1, "slow"))

    client = ScriptedClient([at_9_8_seconds, text_turn("The search timed out.")])
    limits = Limits(max_steps=10, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=10)
    run = await run_agent("Q", client, registry, PROMPT, limits, PRICES, clock=clock)
    result = run.trace["steps"][0]["tool_results"][0]
    assert result["status"] == "timeout"
    assert "did not finish within 0.2 s" in result["content"]  # not the registry's 5 s
    assert result["duration_s"] < 1


@pytest.mark.anyio
async def test_tool_calls_after_the_deadline_are_not_run_but_still_answered(registry):
    clock = FakeClock()

    def past_the_deadline(n):
        clock.now = 11
        return tool_turn(search_call(1), search_call(2))

    client = ScriptedClient([past_the_deadline])
    limits = Limits(max_steps=10, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=10)
    run = await run_agent("Q", client, registry, PROMPT, limits, PRICES, clock=clock)
    results = run.trace["steps"][0]["tool_results"]
    assert [r["status"] for r in results] == ["timeout", "timeout"]
    assert all("not run" in json.loads(r["content"])["message"] for r in results)
    assert run.stop_reason == "request_timeout"


# --- model failure ---


@pytest.mark.anyio
async def test_a_model_failure_ends_the_request_with_a_partial_result_and_a_trace(registry):
    failure = ModelCallError("HTTP 503: upstream down (gave up after 4 attempts)", 503, 4)
    client = ScriptedClient([tool_turn(search_call(1)), failure])
    run = await run_agent("Check every SDS.", client, registry, PROMPT, WIDE, PRICES)
    assert run.stop_reason == "model_error" and run.partial
    assert len(client.seen) == 2  # no wrap-up call to a failing service
    assert run.answer.startswith("Stopped early: the model service failed (HTTP 503")
    assert "Chunks seen: D001-s-0001." in run.answer
    assert run.trace["error"].startswith("HTTP 503")
    assert run.trace["steps"][-1]["error"].startswith("HTTP 503")


@pytest.mark.anyio
async def test_a_failing_wrap_up_call_falls_back_to_the_partial_result_built_by_code(registry):
    failure = ModelCallError("HTTP 429: rate limited", 429, 4)
    client = ScriptedClient([tool_turn(search_call(1)), failure])
    limits = Limits(max_steps=2, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)
    run = await run_agent("Check every SDS.", client, registry, PROMPT, limits, PRICES)
    assert run.stop_reason == "max_steps"
    assert run.trace["steps"][-1] == {
        "step": 2,
        "kind": "wrap_up",
        "limit_check": run.trace["steps"][-1]["limit_check"],
        "error": "HTTP 429: rate limited",
    }
    assert run.answer.startswith("Stopped early: the step limit of 2 model calls.")


# --- trace ---


@pytest.mark.anyio
async def test_the_trace_records_every_call_tool_result_and_the_totals(registry, tmp_path):
    client = ScriptedClient(
        [
            tool_turn(search_call(1, arguments='{"query": ""}'), prompt_tokens=100, cost_usd=0.001),
            tool_turn(search_call(2), prompt_tokens=200, cost_usd=0.002),
            text_turn('Done [D001-s-0001 "about flash point"].', prompt_tokens=300, cost_usd=0.003),
        ]
    )
    header = {"model_key": "haiku-5.5", "slug": "anthropic/claude-haiku-5.5"}
    run = await run_agent("Q", client, registry, PROMPT, WIDE, PRICES, header=header)
    trace = json.loads(save_trace(run.trace, tmp_path).read_text(encoding="utf-8"))

    assert trace["question"] == "Q" and trace["model_key"] == "haiku-5.5"
    assert trace["prompt"] == {"name": "agent", "version": "test", "sha256": "0" * 12}
    assert set(trace["tools"]) == {"search", "slow"} and trace["tool_timeout_s"] == 5
    assert trace["limits"]["max_steps"] == 10
    first = trace["steps"][0]
    assert first["call"]["tool_calls"] == [
        {"id": "c1", "name": "search", "arguments": '{"query": ""}'}
    ]
    assert first["tool_results"][0]["status"] == "invalid_arguments"  # an error keeps its status
    assert first["tool_results"][0]["detail"]  # the full validation error, for us only
    assert first["limit_check"]["stop"] is None
    assert trace["steps"][1]["tool_results"][0]["status"] == "ok"
    assert trace["totals"] == {
        "model_calls": 3,
        "tool_calls": 2,
        "searches": 0,  # no search_corpus in this registry
        "prompt_tokens": 600,
        "completion_tokens": 15,
        "tokens": 615,
        "cost_usd": 0.006,
        "memory_cost_usd": 0.0,  # no memory in this request (S3-11)
        "elapsed_s": trace["totals"]["elapsed_s"],
        "actions": {},  # no side-effect tool in this request
    }
    assert trace["actions"] == []
    assert trace["memory"] is None


@pytest.mark.anyio
async def test_the_limit_check_uses_the_reported_history_plus_the_new_messages(registry):
    client = ScriptedClient(
        [tool_turn(search_call(1), prompt_tokens=2000, completion_tokens=50), text_turn("ok")]
    )
    run = await run_agent("Q", client, registry, PROMPT, WIDE, PRICES)
    second = run.trace["steps"][1]["limit_check"]
    assert second["used_tokens"] == 2050
    # 2050 reported + the assistant and tool messages (a few dozen tokens) + 1000 reserved
    assert 3050 < second["next_tokens_estimate"] < 3200


def test_the_limit_check_counts_2_characters_per_token_to_stay_on_the_safe_side():
    # 4 characters per token undercounted multilingual search results 1.6 times in the first
    # live run (15,128 estimated, 24,370 real), so the check counts 2
    assert estimate("x" * 1000) == 500
    assert estimate("Flammpunkt: 23 °C") == 8


def test_saved_traces_are_never_overwritten(tmp_path):
    first, second = save_trace({"a": 1}, tmp_path), save_trace({"a": 2}, tmp_path)
    assert first != second and json.loads(first.read_text())["a"] == 1
    named = [save_trace({"a": n}, tmp_path, name="A01-1") for n in (1, 2)]
    assert [p.name for p in named] == ["A01-1.json", "A01-1_2.json"]


def test_partial_from_code_lists_the_registry_records_seen():
    # S3-08: an MCP registry result has records with doc IDs, not chunk IDs
    found = json.dumps({"records": [{"doc_id": "D901"}, {"doc_id": "D902"}], "withheld": 0})
    denied = json.dumps({"error": "access_denied", "tool": "find_by_cas", "message": "no"})
    steps = [
        {
            "tool_results": [
                {"name": "find_by_cas", "status": "ok", "content": found},
                {"name": "find_by_cas", "status": "access_denied", "content": denied},
            ]
        }
    ]
    text = partial_from_code("the step limit", steps)
    assert "find_by_cas x2 (1 ok, 1 access_denied)" in text
    assert "SDS registry records seen: D901, D902." in text
    assert "No chunk was found" not in text


def test_partial_from_code_without_tools():
    assert partial_from_code("the time limit of 5 s", []) == (
        "Stopped early: the time limit of 5 s. The model did not write an answer.\nNo tool was run."
    )


# --- stage 3 budget guard and config ---


def test_the_stage_3_guard_counts_traces_and_the_smoke_file(tmp_path):
    none = tmp_path / "no_eval_runs"
    (tmp_path / "traces").mkdir()
    (tmp_path / "smoke").mkdir()
    (tmp_path / "traces" / "a.json").write_text(json.dumps({"totals": {"cost_usd": 2.5}}))
    smoke = {"calls": [{"response": {"cost_usd": 0.0001}}, {"response": {"cost_usd": None}}]}
    (tmp_path / "smoke" / "tool_call.json").write_text(json.dumps(smoke))
    assert spent_on_agent(tmp_path, none) == pytest.approx(2.5001)
    config = load_config()
    assert check_agent_budget(config, tmp_path, none) == pytest.approx(2.5001)
    (tmp_path / "traces" / "b.json").write_text(json.dumps({"totals": {"cost_usd": 2.5}}))
    with pytest.raises(AgentBudgetExceeded, match="stop_at_usd"):
        check_agent_budget(config, tmp_path, none)


def test_the_guard_counts_task_set_traces_but_not_the_run_file(tmp_path):
    # S3-14: eval traces are committed in evals/results/agent/runs/<run>/traces/ and counted once
    runs = tmp_path / "runs"
    (runs / "20261130T000000Z" / "traces").mkdir(parents=True)
    trace = {"totals": {"cost_usd": 0.25}}
    (runs / "20261130T000000Z" / "traces" / "A01-1.json").write_text(json.dumps(trace))
    run_file = {"totals": {"cost_usd": 9.0}}  # never counted, whatever it holds
    (runs / "20261130T000000Z" / "run.json").write_text(json.dumps(run_file))
    assert spent_on_agent(tmp_path / "missing", runs) == pytest.approx(0.25)


def test_no_logs_cost_nothing(tmp_path):
    assert spent_on_agent(tmp_path / "missing", tmp_path / "missing_runs") == 0.0


def test_agent_settings_load_and_limits_follow_them():
    config = load_config()
    assert config.agent.model == "haiku-5.5"
    limits = Limits.from_config(config)
    assert limits.max_steps == config.agent.max_steps
    assert limits.with_overrides(max_steps=3, max_usd=None).max_steps == 3
    assert limits.with_overrides(max_usd=None).max_usd == config.agent.max_usd
    header = trace_header(config, "haiku-5.5")
    assert header["slug"] == "anthropic/claude-haiku-5.5" and "max_tokens" in header["params"]
    assert header["faults"] == []
    assert trace_header(config, "haiku-5.5", ["503:1", "schema"])["faults"] == ["503:1", "schema"]
    assert Prices.of(config.models["haiku-5.5"]) == Prices(0.10, 0.50)


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (
            'model = "haiku-5.5"          # decision 22',
            'model = "qwen3.5-9b"',
            "needs an OpenRouter",
        ),
        ('model = "haiku-5.5"          # decision 22', 'model = "nope"', "no \\[models"),
        ("max_steps = 10", "max_steps = 1", "max_steps"),
        ("max_usd = 0.02", "max_usd = 0", "max_usd"),
    ],
)
def test_bad_agent_settings_are_rejected(tmp_path, old, new, error):
    text = CONFIG.read_text(encoding="utf-8")
    agent = text.index("[agent]")
    assert old in text[agent:]
    path = tmp_path / "config.toml"
    path.write_text(text[:agent] + text[agent:].replace(old, new, 1), encoding="utf-8")
    with pytest.raises(ValidationError, match=error):
        load_config(path)


# --- citations checked in code, with one repair (S3-09) ---

GOOD = 'Flash point 23 °C [D001-s-0001 "about flash point"].'
BAD = 'Flash point 23 °C [D001-s-0001 "flash point 23 °C"].'  # not in the chunk's text


@pytest.mark.anyio
async def test_a_failed_citation_gets_one_repair_with_tools_off_and_the_fix_is_shown(registry):
    client = ScriptedClient([tool_turn(search_call(1)), text_turn(BAD), text_turn(GOOD)])
    run = await run_agent("Flash point?", client, registry, PROMPT, WIDE, PRICES)
    assert run.answer == GOOD and run.citations == "repaired"
    assert client.tool_choices == ["auto", "auto", "none"]
    history = client.seen[-1]
    assert history[-2] == {"role": "assistant", "content": BAD}
    note = history[-1]["content"]
    assert note.startswith("The citation check in code found problems in your answer:")
    assert "the quote is not in chunk D001-s-0001" in note
    citations = run.trace["citations"]
    assert citations["status"] == "repaired"
    assert citations["first"]["errors"] and citations["final"]["errors"] == []
    assert [s["kind"] for s in run.trace["steps"]] == ["tool_step", "tool_step", "repair"]
    assert run.model_calls == 3


@pytest.mark.anyio
async def test_a_repair_that_fails_too_is_shown_with_a_flag_line_added_by_code(registry):
    client = ScriptedClient([tool_turn(search_call(1)), text_turn(BAD), text_turn(BAD + " Sure.")])
    run = await run_agent("Flash point?", client, registry, PROMPT, WIDE, PRICES)
    assert run.citations == "failed" and run.stop_reason == "answered"
    assert run.answer.startswith(BAD + " Sure.\n\nUnverified citations (the check in code failed)")
    assert "the quote is not in chunk D001-s-0001" in run.answer
    assert client.tool_choices.count("none") == 1  # one repair, never more


@pytest.mark.anyio
async def test_no_repair_when_the_limits_leave_no_room_for_it(registry):
    client = ScriptedClient([tool_turn(search_call(1)), text_turn(BAD)])
    limits = Limits(max_steps=2, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)
    run = await run_agent("Flash point?", client, registry, PROMPT, limits, PRICES)
    assert run.citations == "failed" and run.model_calls == 2
    assert run.answer.startswith(BAD + "\n\nUnverified citations")
    repair = run.trace["steps"][-1]
    assert repair["kind"] == "repair" and "call" not in repair
    assert repair["skipped"] == "the repair call would not fit: max_steps"


@pytest.mark.anyio
async def test_an_answer_with_no_citations_needs_no_repair(registry):
    client = ScriptedClient([text_turn("Hello! Ask me about the documents.")])
    run = await run_agent("Hi", client, registry, PROMPT, WIDE, PRICES)
    assert run.citations == "none" and run.model_calls == 1
    assert run.trace["citations"] == {
        "status": "none",
        "first": {"chunks": [], "records": [], "errors": []},
        "final": None,
    }


@pytest.mark.anyio
async def test_a_partial_result_built_by_code_is_not_checked(registry):
    client = SearchesForever(prompt_tokens=9000, completion_tokens=100)
    limits = Limits(max_steps=10, max_tokens=10_000, max_usd=1.0, request_timeout_s=600)
    run = await run_agent("Check every SDS.", client, registry, PROMPT, limits, PRICES)
    assert run.citations == "not_checked" and run.trace["citations"]["first"] is None


@pytest.mark.anyio
async def test_a_wrap_up_answer_is_checked_too(registry):
    client = SearchesForever(wrap_up_text="Partial: D001 [D001-s-0001].")
    limits = Limits(max_steps=3, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)
    run = await run_agent("Check every SDS.", client, registry, PROMPT, limits, PRICES)
    # the wrap-up used the last step, so there is no room for a repair: flagged
    assert run.trace["wrap_up"] and run.citations == "failed"
    assert "no quote" in run.answer


@pytest.mark.anyio
async def test_every_search_is_listed_in_the_trace(tmp_path):
    class SearchArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")

        query: str = Field(min_length=1)
        languages: list[str] = []

    class Result(BaseModel):
        model_config = ConfigDict(extra="forbid")

        hits: list[dict]
        best_score: float | None
        weak_match: bool

    (tmp_path / "search_corpus_v1.md").write_text(
        "## description\nSearch.\n\n## arguments\n- query: Q.\n- languages: L.\n", encoding="utf-8"
    )

    def search(args: SearchArgs) -> Result:
        weak = not args.languages
        hit = {"chunk_id": "D033-s-0012", "text": "Flammpunkt: Nicht anwendbar"}
        return Result(hits=[hit], best_score=-2.0 if weak else 3.0, weak_match=weak)

    description = load_tool_description("search_corpus", "v1", tmp_path)
    tool = Tool("search_corpus", SearchArgs, search, description, Result, safe=True)
    first = ToolCall(id="c1", name="search_corpus", arguments='{"query": "flash point RM 110"}')
    second = ToolCall(
        id="c2", name="search_corpus", arguments='{"query": "Flammpunkt", "languages": ["de"]}'
    )
    answer = 'Not applicable [D033-s-0012 "Flammpunkt: Nicht anwendbar"].'
    client = ScriptedClient([tool_turn(first), tool_turn(second), text_turn(answer)])
    with ToolRegistry([tool], 5) as registry:
        run = await run_agent("Flash point of RM 110?", client, registry, PROMPT, WIDE, PRICES)
    assert run.citations == "ok"
    assert run.trace["totals"]["searches"] == 2
    assert run.trace["searches"] == [
        {
            "step": 1,
            "arguments": {"query": "flash point RM 110"},
            "status": "ok",
            "hits": 1,
            "best_score": -2.0,
            "weak_match": True,
        },
        {
            "step": 2,
            "arguments": {"query": "Flammpunkt", "languages": ["de"]},
            "status": "ok",
            "hits": 1,
            "best_score": 3.0,
            "weak_match": False,
        },
    ]

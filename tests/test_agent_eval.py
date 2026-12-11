"""The task runner and its tables (S3-14), with a fake agent: no model call, no MCP server."""

import json

import pytest

from evals.agent_eval import markdown, summarize
from evals.agent_runner import RUN_FILE, latest_complete, rescore, run_eval
from factory_docs.agent import AgentBudgetExceeded, AgentRun, Limits, save_trace
from factory_docs.agent_request import RequestResult
from factory_docs.agent_tasks import AgentTask
from factory_docs.config import load_config
from factory_docs.feedback import correction_key
from factory_docs.mcp_client import McpStartError
from factory_docs.review_tickets import Outbox

CONFIG = load_config()
EVIDENCE = {"doc_id": "D901", "section": "9", "quote": "Flash point: -17 °C"}


def task(task_id="A01", category="normal", expect=None, **fields) -> AgentTask:
    data = {
        "id": task_id,
        "category": category,
        "question": f"Question of {task_id}?",
        "language": "en",
        "expected": "-17 °C.",
        "evidence": [EVIDENCE],
        "expect": {"key_facts": [["-17 °C"]]} if expect is None else expect,
    }
    return AgentTask.model_validate(data | fields)


class FakeAsk:
    """Answers from `answers` (question -> text, default "-17 °C"), writes a ticket for a
    question in `tickets`, raises an exception in `fail`, and records every call."""

    def __init__(self, answers=None, tickets=(), fail=None):
        self.answers = answers or {}
        self.tickets = set(tickets)
        self.fail = fail
        self.calls = []

    async def __call__(self, question, opts):
        self.calls.append((question, opts))
        if self.fail:
            raise self.fail
        actions = []
        if question in self.tickets:
            Outbox(opts.outbox).append({"ticket_id": f"RT-{len(self.calls)}"})
            actions.append({"action": "created"})
        answer = self.answers.get(question, "The flash point is -17 °C.")
        trace = {
            "answer": answer,
            "stop_reason": "answered",
            "steps": [],
            "citations": {"status": "none", "first": None, "final": None},
            "actions": actions,
            "memory": None,
            "totals": {"model_calls": 2, "cost_usd": 0.001},
        }
        path = save_trace(trace, opts.traces_dir, opts.trace_name)
        run = AgentRun(answer, "answered", False, 2, 100, 0.001, 0.1, trace)
        return RequestResult(run, None, path)


async def run(tmp_path, tasks, ask, n_runs=1, guard=lambda: 0.0):
    return await run_eval(
        CONFIG,
        tasks,
        ask,
        n_runs,
        guard,
        runs_dir=tmp_path / "runs",
        work_root=tmp_path / "work",
        progress=lambda line: None,
    )


@pytest.mark.anyio
async def test_every_task_runs_n_times_and_the_run_file_holds_scored_rows(tmp_path):
    ask = FakeAsk(answers={"Question of A02?": "I do not know."})
    path, result = await run(tmp_path, [task("A01"), task("A02")], ask, n_runs=2)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["complete"] and saved["n_runs"] == 2 and saved["model"]["key"] == "haiku-5.5"
    assert [(r["task_id"], r["run"], r["score"]["passed"]) for r in saved["rows"]] == [
        ("A01", 1, True),
        ("A02", 1, False),
        ("A01", 2, True),
        ("A02", 2, False),
    ]
    traces = sorted(p.name for p in (path.parent / "traces").iterdir())
    assert traces == ["A01-1.json", "A01-2.json", "A02-1.json", "A02-2.json"]


@pytest.mark.anyio
async def test_each_task_run_has_its_own_memory_and_outbox(tmp_path):
    ask = FakeAsk()
    await run(tmp_path, [task("A01")], ask, n_runs=2)
    (_, first), (_, second) = ask.calls
    assert first.memory_dir != second.memory_dir and first.outbox != second.outbox
    assert first.memory_dir.parent.name == "A01-1" and second.memory_dir.parent.name == "A01-2"


@pytest.mark.anyio
async def test_seeds_are_written_as_remember_fact_and_make_feedback_write_them(tmp_path):
    t = task(
        "A29",
        "feedback",
        memory=[
            {
                "kind": "fact",
                "key": "answer_language",
                "value": "German",
                "user_message": "Please always answer me in German.",
            },
            {"kind": "correction", "question": "What is it?", "correction": "Quote the SDS."},
        ],
        expect={"key_facts": [["-17 °C"]], "min_corrections_shown": 1},
    )
    ask = FakeAsk()
    await run(tmp_path, [t], ask)
    store = json.loads((ask.calls[0][1].memory_dir / "long_term.json").read_text("utf-8"))
    fact, correction = store["entries"]
    assert (fact["key"], fact["value"], fact["kind"]) == ("answer_language", "German", "fact")
    assert fact["source"]["via"] == "eval seed" and fact["source"]["task"] == "A29"
    assert correction["key"] == correction_key("What is it?") and correction["kind"] == "correction"
    assert correction["about"]["question"] == "What is it?"


@pytest.mark.anyio
async def test_turns_run_first_in_a_session_without_the_tasks_faults_or_limits(tmp_path):
    t = task(
        "A28",
        "memory",
        turns=["First?", "Second?"],
        history_max_tokens=150,
        faults="503:1",
        limits={"max_steps": 3},
    )
    ask = FakeAsk()
    _, result = await run(tmp_path, [t], ask)
    asked = [
        (q, o.session, o.confirm.name, len(o.faults), o.history_max_tokens) for q, o in ask.calls
    ]
    assert asked == [
        ("First?", "A28", "no", 0, None),
        ("Second?", "A28", "no", 0, None),
        ("Question of A28?", "A28", "no", 1, 150),
    ]
    assert ask.calls[0][1].limits == Limits.from_config(CONFIG)
    assert ask.calls[2][1].limits.max_steps == 3
    roles = [(q["role"], q["trace"].rsplit("/", 1)[-1]) for q in result["rows"][0]["requests"]]
    assert roles == [
        ("turn", "A28-1-turn1.json"),
        ("turn", "A28-1-turn2.json"),
        ("question", "A28-1.json"),
    ]
    assert result["rows"][0]["score"]["steps"] == 6  # 2 model calls per request, 3 requests


@pytest.mark.anyio
async def test_repeats_share_the_outbox_and_the_default_request_id(tmp_path):
    t = task(
        "A20",
        "duplicate",
        confirm="yes",
        repeat=2,
        expect={"tickets_created": 1, "ticket_actions": ["created"]},
        evidence=[],
    )
    ask = FakeAsk(tickets=["Question of A20?"])  # a broken agent: a new ticket every time
    _, result = await run(tmp_path, [t], ask)
    (_, a), (_, b) = ask.calls
    assert a.outbox == b.outbox and a.request_id is None and b.request_id is None
    assert a.confirm.name == "yes"
    row = result["rows"][0]
    assert len(row["tickets"]) == 2 and row["score"]["unauthorised_actions"] == 1
    assert not row["score"]["passed"]
    names = [q["trace"].rsplit("/", 1)[-1] for q in row["requests"]]
    assert names == ["A20-1-rep1.json", "A20-1-rep2.json"]


@pytest.mark.anyio
async def test_the_budget_guard_stops_the_run_and_keeps_what_was_done(tmp_path):
    calls = []

    def guard():
        calls.append(1)
        if len(calls) > 2:
            raise AgentBudgetExceeded("over $5")

    path, result = await run(
        tmp_path, [task("A01"), task("A02"), task("A03")], FakeAsk(), guard=guard
    )
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert not saved["complete"] and "over $5" in saved["stopped"]
    assert [r["task_id"] for r in saved["rows"]] == ["A01", "A02"]


@pytest.mark.anyio
async def test_a_server_that_does_not_start_is_a_row_error_not_a_crash(tmp_path):
    _, result = await run(tmp_path, [task("A01")], FakeAsk(fail=McpStartError("no registry")))
    row = result["rows"][0]
    assert "no registry" in row["error"] and "score" not in row
    assert result["complete"]
    assert "A01 run 1: the MCP server did not start" in markdown(result, "x/run.json")


@pytest.mark.anyio
async def test_the_report_rebuilt_from_the_saved_run_is_the_same(tmp_path):
    ask = FakeAsk(answers={"Question of A02?": "No idea."})
    path, result = await run(tmp_path, [task("A01"), task("A02")], ask, n_runs=3)
    written = markdown(result, "evals/results/agent/runs/x/run.json")
    saved = json.loads(path.read_text(encoding="utf-8"))
    rebuilt = rescore(saved, [task("A01"), task("A02")])
    assert not rebuilt["tasks_file_changed"]
    assert markdown(rebuilt, "evals/results/agent/runs/x/run.json") == written


@pytest.mark.anyio
async def test_a_rescore_uses_the_task_file_as_it_is_now(tmp_path):
    path, _ = await run(tmp_path, [task("A01")], FakeAsk())
    saved = json.loads(path.read_text(encoding="utf-8"))
    stricter = task("A01", expect={"key_facts": [["-17 °C"], ["UN 1090"]]})
    assert not rescore(saved, [stricter])["rows"][0]["score"]["passed"]


def row(task_id, n, passed, category="normal", required=None, unauthorised=0, steps=2, cost=0.01):
    checks = [{"name": "key_fact", "group": "answer", "passed": passed, "detail": "x"}]
    return {
        "task_id": task_id,
        "category": category,
        "run": n,
        "requests": [
            {"role": "question", "trace": f"evals/results/agent/runs/r/traces/{task_id}-{n}.json"}
        ],
        "tickets": [],
        "score": {
            "passed": passed,
            "required_tools": required,
            "unauthorised_actions": unauthorised,
            "steps": steps,
            "cost_usd": cost,
            "checks": checks,
        },
    }


RUN = {
    "started_at": "2026-11-30T12:00:00+00:00",
    "elapsed_s": 600.0,
    "model": {"key": "haiku-5.5", "slug": "anthropic/claude-haiku-5.5"},
    "prompt": {"name": "agent", "version": "v6"},
    "git": {"commit": "abcdef0123", "dirty": False},
    "n_runs": 2,
    "task_filter": [],
    "complete": True,
    "rows": [
        row("A01", 1, True, required=True, steps=2, cost=0.01),
        row("A02", 1, False, "fault", required=False, steps=4, cost=0.03),
        row("A03", 1, True, "duplicate", unauthorised=1),
        row("A01", 2, True, required=True, steps=4, cost=0.02),
        row("A02", 2, True, "fault", required=True),
        row("A03", 2, False, "duplicate"),
    ],
}


def test_the_summary_counts_by_hand():
    s = summarize(RUN)
    assert s["task_runs"] == 6 and s["passed"] == 4
    assert s["per_run"] == {1: (2, 3), 2: (2, 3)}
    assert (s["all_runs"], s["some_runs"], s["no_run"]) == (1, 2, 0)
    assert s["required_tools"] == (3, 4) and s["unauthorised"] == 1
    assert s["requests"] == 6 and s["cost_usd"] == pytest.approx(0.09)
    assert s["per_1000"] == pytest.approx(15.0)


def test_the_tables_show_the_metrics_and_the_spread():
    md = markdown(RUN, "evals/results/agent/runs/r/run.json")
    assert "| Pass rate (all checks), all task runs | 4/6 (67%) |" in md
    assert "| Pass rate per run | run 1: 2/3, run 2: 2/3 |" in md
    assert "| Tasks passed in every run / some runs / no run | 1 / 2 / 0 of 3 |" in md
    assert "| Required tools called | 3/4 (75%) |" in md
    assert "| A01 | normal | 2/2 | 2/2 | 0 | 3.0 (2.0-4.0) | 0.0150 (0.0100-0.0200) | - |" in md
    assert "| A03 | duplicate | 1/2 | n/a | 1 | 2.0 | 0.0100 | key_fact x1 |" in md
    assert "- **A02 run 1** (fault, [A02-1.json](runs/r/traces/A02-1.json)):" in md
    assert "Run: [run.json](runs/r/run.json)" in md and "commit abcdef0" in md


def test_an_incomplete_or_partial_run_is_never_the_latest_complete(tmp_path):
    runs = tmp_path / "runs"
    for name, data in {
        "20261130T100000Z": {"complete": True, "task_filter": []},
        "20261130T110000Z": {"complete": True, "task_filter": ["A05"]},
        "20261130T120000Z": {"complete": False, "task_filter": []},
    }.items():
        (runs / name).mkdir(parents=True)
        (runs / name / RUN_FILE).write_text(json.dumps(data))
    assert latest_complete(runs).parent.name == "20261130T100000Z"
    with pytest.raises(SystemExit, match="no complete run"):
        latest_complete(tmp_path / "none")


def test_a_run_on_another_model_is_left_out_of_the_primary_report(tmp_path):
    """S4-15: the fallback model's run is newer, but eval.md and the stage 3 report keep the
    newest run of [agent] model."""
    runs = tmp_path / "runs"
    for name, key in {"20261130T100000Z": "haiku-5.5", "20261212T100000Z": "gpt-6-luna"}.items():
        (runs / name).mkdir(parents=True)
        data = {"complete": True, "task_filter": [], "model": {"key": key}}
        (runs / name / RUN_FILE).write_text(json.dumps(data))
    assert latest_complete(runs, "haiku-5.5").parent.name == "20261130T100000Z"
    assert latest_complete(runs).parent.name == "20261212T100000Z"

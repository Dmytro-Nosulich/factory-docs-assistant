"""The `make run-agent` sample dialogs (S3-15): the loop over `[run] agent_samples`, and the display
of one request that `make agent` shares; fake requests and a committed trace, no model call."""

import json

import pytest

from evals.agent_samples import run_samples
from factory_docs.agent import AgentBudgetExceeded, AgentRun, save_trace
from factory_docs.agent_display import print_request
from factory_docs.agent_request import RequestResult
from factory_docs.agent_tasks import AgentTask
from factory_docs.config import ROOT, load_config
from factory_docs.mcp_client import McpStartError
from factory_docs.review_tickets import AlwaysNo, Outbox, ReviewTickets

CONFIG = load_config()
TRACE = ROOT / "evals/results/agent/runs/20261130T100501Z/traces/A27-1.json"


def task(task_id="A01", **fields) -> AgentTask:
    data = {
        "id": task_id,
        "category": "normal",
        "question": f"Question of {task_id}?",
        "language": "en",
        "expected": "-17 °C.",
        "evidence": [{"doc_id": "D901", "section": "9", "quote": "Flash point: -17 °C"}],
        "expect": {"key_facts": [["-17 °C"]]},
    }
    return AgentTask.model_validate(data | fields)


class FakeAsk:
    """Answers every question with `answer` and stop reason `stop`, or raises `fail`."""

    def __init__(self, answer="The flash point is -17 °C.", stop="answered", fail=None):
        self.answer, self.stop, self.fail = answer, stop, fail
        self.questions = []

    async def __call__(self, question, opts):
        self.questions.append(question)
        if self.fail:
            raise self.fail
        trace = {
            "answer": self.answer,
            "stop_reason": self.stop,
            "steps": [],
            "citations": {"status": "none", "first": None, "final": None},
            "actions": [],
            "memory": None,
            "totals": {"model_calls": 1, "cost_usd": 0.001},
        }
        path = save_trace(trace, opts.traces_dir, opts.trace_name)
        run = AgentRun(self.answer, self.stop, False, 1, 100, 0.001, 0.1, trace)
        return RequestResult(run, None, path)


async def samples(tmp_path, tasks, ask, guard=lambda: 0.0):
    lines = []
    outcomes = await run_samples(tasks, CONFIG, ask, guard, out_root=tmp_path, show=lines.append)
    return outcomes, "\n".join(lines)


@pytest.mark.anyio
async def test_each_sample_runs_its_turns_then_its_question_in_order(tmp_path):
    ask = FakeAsk()
    tasks = [task("A01"), task("A02", turns=["Earlier?"], question="And now?")]
    outcomes, shown = await samples(tmp_path, tasks, ask)
    assert ask.questions == ["Question of A01?", "Earlier?", "And now?"]
    assert [o.task_id for o in outcomes] == ["A01", "A02"]
    assert all(o.problem is None and o.failed_checks == [] for o in outcomes)
    assert outcomes[1].cost_usd == pytest.approx(0.002)
    assert "Sample A02 (normal, after 1 earlier turn(s) in one session)" in shown
    assert "Expected: -17 °C." in shown
    assert shown.count("checks all passed") == 2


@pytest.mark.anyio
async def test_traces_go_to_one_samples_dir(tmp_path):
    await samples(tmp_path, [task("A01"), task("A02")], FakeAsk())
    [run_dir] = tmp_path.iterdir()
    assert sorted(p.name for p in (run_dir / "traces").iterdir()) == ["A01-1.json", "A02-1.json"]


@pytest.mark.anyio
async def test_a_failed_check_is_shown_but_is_not_a_problem(tmp_path):
    [o], shown = await samples(tmp_path, [task()], FakeAsk(answer="I do not know."))
    assert o.problem is None
    assert o.failed_checks == ["key_fact"]
    assert "checks failed key_fact (for information" in shown


@pytest.mark.anyio
async def test_a_model_error_is_a_problem(tmp_path):
    [o], shown = await samples(tmp_path, [task()], FakeAsk(stop="model_error"))
    assert "model error" in o.problem
    assert "A01: NOT SHOWN: model error" in shown


@pytest.mark.anyio
async def test_a_server_that_does_not_start_is_a_problem_not_a_crash(tmp_path):
    [o], _ = await samples(tmp_path, [task()], FakeAsk(fail=McpStartError("no registry")))
    assert "did not start" in o.problem


@pytest.mark.anyio
async def test_the_budget_guard_stops_the_samples(tmp_path):
    def guard():
        raise AgentBudgetExceeded("over")

    ask = FakeAsk()
    with pytest.raises(AgentBudgetExceeded):
        await samples(tmp_path, [task()], ask, guard)
    assert ask.questions == []


def test_print_request_shows_what_make_agent_shows(tmp_path, capsys):
    trace = json.loads(TRACE.read_text(encoding="utf-8"))
    t = trace["totals"]
    run = AgentRun(
        trace["answer"],
        trace["stop_reason"],
        trace["partial"],
        t["model_calls"],
        t["tokens"],
        t["cost_usd"],
        t["elapsed_s"],
        trace,
    )
    tickets = ReviewTickets(Outbox(tmp_path / "outbox.jsonl"), AlwaysNo(), "r", "q")
    result = RequestResult(run, tickets, TRACE, ["public"])
    print_request(trace["question"], result, [], 1.0, 5.0)
    out = capsys.readouterr().out
    assert "MCP server sds-registry" in out
    assert "with groups public; tools lookup_product, find_by_cas" in out
    assert f"Question: {trace['question']}" in out
    assert trace["answer"] in out
    assert "step 1 " in out
    assert "Citations: " in out
    assert "Session A27 turn 2" in out
    assert f"Stop reason: answered; {t['model_calls']} model calls" in out
    assert f"stage 3 so far ${1.0 + t['cost_usd']:.4f} of $5.00" in out
    assert "Trace: evals/results/agent/runs/20261130T100501Z/traces/A27-1.json" in out

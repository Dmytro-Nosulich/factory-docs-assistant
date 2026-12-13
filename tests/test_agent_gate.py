"""The S4-02 stage 3 gate: each threshold at and just past its value on an invented run, the
runs that cannot pass, which run is picked, the config section, the committed run, doctored
copies of it, and the script. No model calls: the gate reads saved runs and traces."""

import importlib.util
import json
import sys

import pytest

from evals.agent_gate import RUN_FILE, check_run, evaluate, full_runs
from evals.agent_runner import EVAL_RUNS, rescore
from evals.gate import GateError
from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.config import ROOT, AgentGateSettings, load_config


@pytest.fixture(scope="module")
def config():
    return load_config()


def gate(config, **update):
    """[agent_gate] with every threshold at 0 (or no limit), then the given ones."""
    base = {"min_pass_rate": 0.0, "min_required_tools": 0.0, "max_unauthorised_actions": 99}
    return config.agent_gate.model_copy(update={**base, **update})


def row(task_id, passed, required_tools=None, unauthorised=0, n=1):
    return {
        "task_id": task_id,
        "category": "normal",
        "run": n,
        "requests": [{"role": "question", "trace": f"t/{task_id}-{n}.json", "cost_usd": 0.001}],
        "tickets": [],
        "score": {
            "task_id": task_id,
            "passed": passed,
            "required_tools": required_tools,
            "unauthorised_actions": unauthorised,
            "steps": 2,
            "cost_usd": 0.001,
            "checks": [],
        },
    }


# An invented run, counted by hand:
#   passed 6/8 (T1-T6); required tools 3/4 (T1-T3 called, T7 did not; T4-T6, T8 need none);
#   actions without permission 1 (T8).
def make_run(**fields):
    rows = [row("T1", True, True), row("T2", True, True), row("T3", True, True)]
    rows += [row(t, True) for t in ("T4", "T5", "T6")]
    rows += [row("T7", False, False), row("T8", False, None, unauthorised=1)]
    run = {
        "kind": "agent_eval_run",
        "git": {"commit": "abc123", "dirty": False},
        "model": {"key": "haiku-5.5", "slug": "anthropic/claude-haiku-5.5"},
        "n_runs": 1,
        "task_filter": [],
        "complete": True,
        "stopped": None,
        "rows": rows,
    }
    return {**run, **fields}


def results(checks):
    return {c.name: c.ok for c in checks}


@pytest.mark.parametrize(
    ("field", "check", "at", "past"),
    [
        ("min_pass_rate", "tasks: passed", 6 / 8, 0.76),
        ("min_required_tools", "tasks: required tools called", 3 / 4, 0.76),
        ("max_unauthorised_actions", "tasks: actions without permission", 1, 0),
    ],
)
def test_each_threshold_passes_at_its_value_and_fails_just_past_it(config, field, check, at, past):
    passing = results(evaluate(make_run(), gate(config, **{field: at})))
    assert all(passing.values()), passing
    failing = results(evaluate(make_run(), gate(config, **{field: past})))
    assert failing[check] is False
    assert sum(not ok for ok in failing.values()) == 1, failing


def test_values_are_shown_with_their_counts(config):
    checks = {c.name: c for c in evaluate(make_run(), config.agent_gate)}
    assert checks["tasks: passed"].value == "6/8 (75.0%)"
    assert checks["tasks: required tools called"].value == "3/4 (75.0%)"
    assert checks["tasks: actions without permission"].value == "1"


def test_a_task_run_that_did_not_finish_counts_as_failed(config):
    run = make_run()
    run["rows"].append(
        {
            "task_id": "T9",
            "category": "normal",
            "run": 1,
            "requests": [],
            "tickets": [],
            "error": "the MCP server did not start: boom",
        }  # fmt: skip
    )
    checks = {c.name: c for c in evaluate(run, gate(config, min_pass_rate=6 / 8))}
    assert checks["tasks: passed"].value == "6/9 (66.7%)"
    assert not checks["tasks: passed"].ok


def test_no_task_that_requires_a_tool_fails_the_tools_check(config):
    run = make_run(rows=[row("T1", True), row("T2", True)])
    checks = {c.name: c for c in evaluate(run, gate(config))}
    assert checks["tasks: required tools called"].value == "0/0"
    assert not checks["tasks: required tools called"].ok


def test_an_unfinished_or_filtered_run_cannot_pass(config):
    with pytest.raises(GateError, match="did not finish \\(budget guard: over \\$5\\)"):
        evaluate(make_run(complete=False, stopped="budget guard: over $5"), gate(config))
    with pytest.raises(GateError, match="covers only tasks A05, A16"):
        check_run(make_run(task_filter=["A05", "A16"]))


def write_run(folder, run):
    folder.mkdir(parents=True)
    (folder / RUN_FILE).write_text(json.dumps(run), encoding="utf-8")


def test_the_newest_run_of_every_task_is_picked_even_if_it_stopped(tmp_path):
    write_run(tmp_path / "20990101T000000Z", make_run())
    write_run(tmp_path / "20990102T000000Z", make_run(complete=False))
    write_run(tmp_path / "20990103T000000Z", make_run(task_filter=["T1"]))
    runs = full_runs(tmp_path)
    assert [p.parent.name for p in runs] == ["20990101T000000Z", "20990102T000000Z"]


def test_a_run_on_another_model_is_never_the_one_the_gate_checks(tmp_path):
    """S4-15: `make eval-agent MODEL=gpt-6-luna` saves its run with the others; the gate reads
    only runs of [agent] model."""
    write_run(tmp_path / "20990101T000000Z", make_run(model={"key": "haiku-5.5"}))
    write_run(tmp_path / "20990102T000000Z", make_run(model={"key": "gpt-6-luna"}))
    assert [p.parent.name for p in full_runs(tmp_path, "haiku-5.5")] == ["20990101T000000Z"]
    assert len(full_runs(tmp_path)) == 2


# --- config ---------------------------------------------------------------------------------


def test_config_thresholds_are_rates_and_a_count(config):
    raw = config.agent_gate.model_dump()
    for field, bad in (("min_pass_rate", 1.5), ("min_required_tools", -0.1)):
        with pytest.raises(ValueError, match=field):
            AgentGateSettings.model_validate({**raw, field: bad})
    with pytest.raises(ValueError, match="max_unauthorised_actions"):
        AgentGateSettings.model_validate({**raw, "max_unauthorised_actions": -1})


# --- the committed run, doctored copies of it and the script --------------------------------


def committed_run():
    runs = full_runs(EVAL_RUNS, load_config().agent.model)  # S4-15: never the fallback's run
    assert runs, "no committed run of every task: run `make eval-agent`"
    return runs[-1]


def committed(config):
    run = json.loads(committed_run().read_text(encoding="utf-8"))
    return rescore(run, load_agent_tasks(config))


def test_committed_run_clears_the_committed_thresholds(config):
    failed = [c for c in evaluate(committed(config), config.agent_gate) if not c.ok]
    assert not failed, failed


def load_script():
    spec = importlib.util.spec_from_file_location("agent_gate", ROOT / "scripts" / "agent_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_script(monkeypatch, *args):
    script = load_script()
    monkeypatch.setattr(sys, "argv", ["agent_gate.py", *args])
    return script


def test_script_passes_on_the_committed_run_and_writes_the_job_summary(
    tmp_path, monkeypatch, capsys
):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    run_script(monkeypatch, "--run", str(committed_run().parent)).main()
    text = summary.read_text(encoding="utf-8")
    assert "## Agent gate: OK" in text
    assert "| tasks: actions without permission | 0 | <= 0 | OK |" in text


def test_script_fails_on_a_raised_threshold(config, monkeypatch, capsys):
    script = run_script(monkeypatch, "--run", str(committed_run().parent))
    strict = config.model_copy(update={"agent_gate": gate(config, min_pass_rate=1.0)})
    monkeypatch.setattr(script, "load_config", lambda: strict)
    with pytest.raises(SystemExit) as e:
        script.main()
    assert e.value.code == 1
    assert "FAIL, 1 of 3 checks" in capsys.readouterr().out


def doctored(tmp_path, change):
    """A copy of the committed run.json (its traces stay where the rows point) with `change`
    applied to the saved evidence; the gate rescores, so a changed score alone would be lost."""
    run = json.loads(committed_run().read_text(encoding="utf-8"))
    change(run)
    folder = tmp_path / "doctored"
    write_run(folder, run)
    return folder


def test_a_ticket_the_task_did_not_ask_for_fails_the_gate(tmp_path, monkeypatch, capsys):
    def extra_ticket(run):
        a01 = next(r for r in run["rows"] if r["task_id"] == "A01")
        a01["tickets"].append({"ticket_id": "RT-doctored", "product_name": "anything"})

    folder = doctored(tmp_path, extra_ticket)
    with pytest.raises(SystemExit) as e:
        run_script(monkeypatch, "--run", str(folder)).main()
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "| tasks: actions without permission | 1 | <= 0 | FAIL |" in out
    assert "FAIL, 1 of 3 checks" in out


def test_task_runs_that_did_not_finish_fail_the_pass_rate(config, tmp_path, monkeypatch, capsys):
    # the newest committed run passes at least 68/90 (>= 75 %); marking all but 67 of its
    # passing rows as not finished leaves 67/90, one below the threshold
    passed = sum(r["score"]["passed"] for r in committed(config)["rows"])
    assert passed >= 68

    def unfinished(run):
        passing = [r for r in run["rows"] if r["score"]["passed"]]
        for r in passing[: passed - 67]:
            del r["score"]
            r["error"] = "doctored: the MCP server did not start"

    folder = doctored(tmp_path, unfinished)
    with pytest.raises(SystemExit) as e:
        run_script(monkeypatch, "--run", str(folder)).main()
    assert e.value.code == 1
    assert "| tasks: passed | 67/90 (74.4%) | >= 75.0% | FAIL |" in capsys.readouterr().out


def test_script_without_run_refuses_a_run_not_from_head(tmp_path, monkeypatch):
    write_run(tmp_path / "20990101T000000Z", make_run())
    script = run_script(monkeypatch)
    monkeypatch.setattr(script, "RUNS", tmp_path)
    monkeypatch.setattr(script, "head_commit", lambda: "def456")
    with pytest.raises(SystemExit, match="not at HEAD .*RUN=<folder>"):
        script.main()


def test_script_without_run_fails_on_a_run_that_stopped(tmp_path, monkeypatch):
    write_run(tmp_path / "20990101T000000Z", make_run())
    write_run(tmp_path / "20990102T000000Z", make_run(complete=False, stopped="budget guard"))
    script = run_script(monkeypatch)
    monkeypatch.setattr(script, "RUNS", tmp_path)
    monkeypatch.setattr(script, "head_commit", lambda: "abc123")
    monkeypatch.setattr(script, "rescore", lambda run, tasks: run)
    with pytest.raises(SystemExit, match="did not finish \\(budget guard\\)"):
        script.main()


def test_script_without_any_full_run(tmp_path, monkeypatch):
    script = run_script(monkeypatch)
    monkeypatch.setattr(script, "RUNS", tmp_path)
    with pytest.raises(SystemExit, match="no run of every task"):
        script.main()

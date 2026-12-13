"""The one-command runs: preflight checks, samples and make recipes of `make run-rag` (S2-15),
`make run-agent` (S3-15) and the stage 4 `make run` (S4-22)."""

import re
import subprocess

import pytest
from pydantic import ValidationError

from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.config import ROOT, RunSettings, load_config
from factory_docs.dev_questions import load_dev
from factory_docs.pipeline import (
    KEY,
    agent_preflight_problems,
    preflight_problems,
    sample_questions,
    sample_tasks,
    service_preflight_problems,
)
from factory_docs.service.auth import PLACEHOLDER


def test_preflight_passes_with_a_key_and_budget_left():
    config = load_config()
    assert preflight_problems(config, {KEY: "sk-test"}, 0.0) == []


def test_preflight_fails_without_a_key():
    config = load_config()
    for env in ({}, {KEY: ""}, {KEY: "   "}):
        [problem] = preflight_problems(config, env, 0.0)
        assert "OPENROUTER_API_KEY is not set" in problem


def test_preflight_fails_at_the_budget_guard():
    config = load_config()
    limit = config.answer.stop_at_usd
    assert preflight_problems(config, {KEY: "k"}, limit - 0.01) == []
    [problem] = preflight_problems(config, {KEY: "k"}, limit)
    assert "stop_at_usd" in problem
    assert len(preflight_problems(config, {}, limit + 1)) == 2


def test_committed_sample_questions_are_dev_questions_in_order():
    config = load_config()
    picked = sample_questions(config.run.sample_questions, load_dev())
    assert [q.id for q in picked] == config.run.sample_questions
    # at least one answer in a language other than English, and one refusal to show
    assert {q.language for q in picked} - {"en"}
    assert any(not q.answerable for q in picked)


def test_unknown_sample_question_is_rejected():
    with pytest.raises(ValueError, match="V99"):
        sample_questions(["V01", "V99"], load_dev())


def test_make_run_rag_runs_every_step_in_order():
    out = subprocess.run(
        ["make", "-n", "run-rag"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    steps = [
        "scripts/preflight.py",
        "scripts/parse_corpus.py",
        "scripts/clean_corpus.py",
        "scripts/ingest.py",
        "scripts/build_index.py --if-stale",
        "scripts/check_retrieval_gold.py",
        "scripts/check_dev_questions.py",
        "scripts/section_labels.py",
        "scripts/eval_retrieval.py",
        "scripts/eval_refusal.py",
        "scripts/eval_answers.py",
        "scripts/sample_answers.py",
        "scripts/cost_report.py",
        "scripts/eval_gate.py",
    ]
    positions = [out.find(step) for step in steps]
    assert -1 not in positions, [s for s, p in zip(steps, positions, strict=True) if p == -1]
    assert positions == sorted(positions)


def make_steps(*args: str) -> str:
    return subprocess.run(
        ["make", "-n", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def test_agent_preflight_needs_the_key_and_stage_3_budget_left():
    config = load_config()
    limit = config.agent.stop_at_usd
    assert agent_preflight_problems(config, {KEY: "sk-test"}, limit - 0.01) == []
    [problem] = agent_preflight_problems(config, {KEY: " "}, 0.0)
    assert "OPENROUTER_API_KEY is not set" in problem
    [problem] = agent_preflight_problems(config, {KEY: "k"}, limit)
    assert "[agent] stop_at_usd" in problem
    assert len(agent_preflight_problems(config, {}, limit + 1)) == 2


def test_the_stage_3_guard_is_not_the_stage_2_guard():
    config = load_config().model_copy(deep=True)
    config.answer.stop_at_usd, config.agent.stop_at_usd = 1.0, 10.0
    assert agent_preflight_problems(config, {KEY: "k"}, 5.0) == []
    assert len(preflight_problems(config, {KEY: "k"}, 5.0)) == 1


def test_committed_agent_samples_are_tasks_in_order():
    config = load_config()
    picked = sample_tasks(config.run.agent_samples, load_agent_tasks(config))
    assert [t.id for t in picked] == config.run.agent_samples
    # a session dialog, the MCP denial and a feedback correction are shown
    assert any(t.turns for t in picked)
    assert {"mcp_denial", "feedback"} <= {t.category.value for t in picked}


def test_unknown_agent_sample_is_rejected():
    with pytest.raises(ValueError, match="A99"):
        sample_tasks(["A01", "A99"], load_agent_tasks(load_config()))


@pytest.mark.parametrize("samples", [[], ["A01", "A01"]])
def test_agent_samples_must_be_given_and_distinct(samples):
    with pytest.raises(ValidationError, match="agent_samples"):
        RunSettings.model_validate(
            {
                "sample_questions": ["V01"],
                "agent_samples": samples,
                "service": load_config().run.service.model_dump(),
            }
        )


def test_make_run_agent_runs_every_stage_3_step_in_order():
    out = make_steps("run-agent")
    steps = [
        "scripts/preflight.py --stage 3",
        "scripts/parse_corpus.py",
        "scripts/clean_corpus.py",
        "scripts/ingest.py",
        "scripts/build_index.py --if-stale",
        "scripts/build_registry.py",
        "scripts/check_agent_tasks.py",
        "scripts/eval_agent.py",
        "scripts/agent_samples.py",
        "scripts/eval_agent.py --report",
    ]
    start = 0
    for step in steps:
        found = out.find(step, start)
        assert found != -1, f"{step} missing or out of order"
        start = found + len(step)
    # no stage 2 model calls in the stage 3 run
    for stage_2 in ("eval_answers.py", "eval_refusal.py", "sample_answers.py"):
        assert stage_2 not in out


def test_make_run_agent_passes_runs_to_the_task_set_eval():
    out = make_steps("run-agent", "RUNS=1")
    assert re.search(r"scripts/eval_agent\.py\s+--runs 1\b", out)


def test_make_run_runs_every_stage_4_step_in_order():
    out = make_steps("run")
    steps = [
        "scripts/preflight.py --stage 4",
        "scripts/eval_guardrails.py",  # free, before the slow build
        "docker compose up -d --build",
        "scripts/service_run.py",
    ]
    positions = [out.index(step) for step in steps]
    assert positions == sorted(positions)
    # no earlier stage's paid step runs
    for earlier in ("eval_agent.py", "eval_answers.py", "run_extraction", "bench.py"):
        assert earlier not in out
    assert "--url http://x:1" in make_steps("run", "API_URL=http://x:1")


SECRET = "s" * 32


@pytest.mark.parametrize(
    "env, problem",
    [
        ({KEY: "k"}, "no `demo` key"),  # no API_KEYS at all
        ({KEY: "k", "API_KEYS": f"demo:{PLACEHOLDER}"}, "placeholder"),
        ({KEY: "k", "API_KEYS": f"ehs-demo:{SECRET}"}, "no `demo` key"),
        ({KEY: "k", "API_KEYS": f"nobody:{SECRET}"}, "no [api.keys.nobody] table"),
        ({KEY: "k", "API_KEYS": "demo:short"}, "shorter than"),
    ],
)
def test_service_preflight_needs_the_run_key_in_api_keys(env, problem):
    [found] = service_preflight_problems(load_config(), env)
    assert problem in found
    assert SECRET not in found and PLACEHOLDER not in found.replace("placeholder", "")


def test_service_preflight_passes_with_both_keys_and_names_a_missing_openrouter_key():
    config = load_config()
    assert config.run.service.key == "demo"
    env = {KEY: "sk-test", "API_KEYS": f"demo:{SECRET},bench:{'b' * 32}"}
    assert service_preflight_problems(config, env) == []
    [problem] = service_preflight_problems(config, env | {KEY: ""})
    assert "OPENROUTER_API_KEY is not set" in problem
    assert len(service_preflight_problems(config, {})) == 2


def test_the_run_key_and_the_job_must_fit_the_config():
    config = load_config()
    data = config.model_dump()
    data["run"]["service"]["key"] = "nobody"
    with pytest.raises(ValidationError, match=r"\[run.service\] key 'nobody'"):
        type(config).model_validate(data)
    data["run"]["service"]["key"] = "demo"
    data["run"]["service"]["job"] = ["T01"] * (config.jobs.max_questions + 1)
    with pytest.raises(ValidationError, match="max_questions"):
        type(config).model_validate(data)

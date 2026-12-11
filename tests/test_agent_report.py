"""The stage 3 report (S3-16): the `make agent-errors` listing, the generated metrics section of
docs/reports/stage-3.md (the root REPORT.md until S4-01), and the numbers and facts its
hand-written sections quote from the committed runs and first-run traces. The unit cases are
invented and counted by hand."""

import json
import re
from statistics import mean

import pytest

from evals.agent_errors import (
    RunPasses,
    answer_language,
    failed_rows,
    format_failures,
    selected,
    task_passes,
)
from evals.agent_eval import REPORT_END, REPORT_START, report_section, runs_table
from evals.agent_runner import EVAL_RUNS, complete_runs, rel, rescore
from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.config import ROOT, load_config


def check(name: str, passed: bool, detail: str = "") -> dict:
    return {"name": name, "group": "answer", "passed": passed, "detail": detail}


def row(task_id: str, n: int, passed: bool, cost: float = 0.001, steps: int = 2) -> dict:
    checks = [check("stop_reason", True, "answered")]
    if not passed:
        checks.append(check("forbidden_fact", False, "Tolstoy stated"))
    trace = f"evals/results/agent/runs/X/traces/{task_id}-{n}.json"
    return {
        "task_id": task_id,
        "category": "no_answer",
        "run": n,
        "requests": [{"role": "question", "trace": trace}],
        "tickets": [],
        "score": {
            "task_id": task_id,
            "passed": passed,
            "required_tools": None,
            "unauthorised_actions": 0,
            "tickets": 0,
            "expected_tickets": 0,
            "steps": steps,
            "cost_usd": cost,
            "checks": checks,
        },
    }


TRACE = {
    "stop_reason": "answered",
    "citations": {"status": "none"},
    "totals": {"model_calls": 2, "cost_usd": 0.0012},
    "steps": [
        {
            "step": 1,
            "kind": "tool_step",
            "call": {"content": "Ich suche das."},
            "tool_results": [
                {"name": "lookup_product", "arguments": '{"name": "X"}', "status": "ok"}
            ],
        },
        {"step": 2, "kind": "tool_step", "call": {"content": "The answer is X."}},
    ],
    "memory": {
        "long_term": {
            "facts_shown": [{"key": "answer_language", "value": "German"}],
            "corrections_shown": [],
        },
        "writes": [],
    },
    "answer": "The flash point of the product is not stated in the documents I searched.",
}


def fake_run() -> dict:
    return {
        "rows": [
            row("A91", 1, True),
            row("A92", 1, False),
            row("A91", 2, True),
            row("A92", 2, False),
        ]
        + [
            {
                "task_id": "A93",
                "category": "normal",
                "run": 1,
                "requests": [],
                "error": "the MCP server did not start: boom",
            }
        ],
        "prompt": {"name": "agent", "version": "v9"},
        "git": {"commit": "abcdef1234"},
    }


def test_selected_and_task_passes_count_an_unfinished_run_as_failed():
    run = fake_run()
    assert [selected(r) for r in run["rows"]] == [False, True, False, True, True]
    assert [(r["task_id"], r["run"]) for r in failed_rows(run)] == [
        ("A92", 1),
        ("A92", 2),
        ("A93", 1),
    ]
    assert task_passes(run) == {"A91": (2, 2), "A92": (0, 2), "A93": (0, 1)}


def test_format_failures_shows_checks_tools_memory_language_and_history():
    run = fake_run()
    traces = {q["trace"]: TRACE for r in failed_rows(run) for q in r["requests"]}
    history = [RunPasses("R1", {"A92": (1, 3)}), RunPasses("R2", {"A92": (0, 2), "A93": (0, 1)})]
    text = format_failures(run, "runs/X/run.json", {"A92": "Who wrote it?"}, traces, history)
    assert text.startswith(
        "Run runs/X/run.json: 3 of 5 task runs failed a check (2 tasks: A92, A93)"
    )
    assert "A92 run 1 (no_answer): Who wrote it?" in text
    assert "FAILED forbidden_fact: Tolstoy stated" in text
    assert 'step 1 tool_step "Ich suche das."' in text
    assert 'lookup_product {"name": "X"} -> ok' in text
    assert "facts shown answer_language=German; corrections shown 0; writes none" in text
    assert "answer (en): The flash point" in text
    assert "did not finish: the MCP server did not start: boom" in text
    assert "| A92 | 1/3 | 0/2 |" in text and "| A93 | - | 0/1 |" in text


def test_answer_language_ignores_citations_and_the_flag_line():
    german = (
        "Der Flammpunkt beträgt -17 °C laut dem Sicherheitsdatenblatt "
        '[D003-s-0017 "the flash point is -17 °C"].'
    )
    assert answer_language(german) == "de"


def test_runs_table_has_one_row_per_run_with_its_rates():
    run = {**fake_run(), "rows": [r for r in fake_run()["rows"] if "score" in r]}
    lines = runs_table([("evals/results/agent/runs/R1/run.json", run)])
    assert lines[2] == (
        "| [R1](../../evals/results/agent/runs/R1/) | abcdef1 | agent v9 | 2/4 (50%) | 1, 1 | 0/0 "
        "| 0 | 4 | $0.0040 | $1.00 |"
    )


# --- the committed files the report quotes ---------------------------------------------------

REPORT = ROOT / "docs" / "reports" / "stage-3.md"
PINNED = "20261130T104629Z"  # the run the hand-written sections analyse
EARLIER = "20261130T100501Z"  # the S3-14 run on the same code and prompt
FIRST_RUNS = ROOT / "evals" / "results" / "agent" / "first_runs"


MODEL = load_config().agent.model  # the report covers [agent] model only (S4-15)


def load(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def committed():
    tasks = load_agent_tasks(load_config())
    runs = {p.parent.name: rescore(load(p), tasks) for p in complete_runs(model_key=MODEL)}
    return tasks, runs, REPORT.read_text(encoding="utf-8")


def trace(stamp: str, name: str) -> dict:
    return load(EVAL_RUNS / stamp / "traces" / f"{name}.json")


def first(stamp: str) -> dict:
    return load(FIRST_RUNS / f"{stamp}.json")


def lookups(t: dict) -> list[str]:
    return [
        json.loads(r["arguments"])["name"]
        for s in t["steps"]
        for r in s.get("tool_results", [])
        if r["name"] == "lookup_product"
    ]


def tools(t: dict) -> list[tuple[str, str]]:
    return [(r["name"], r["status"]) for s in t["steps"] for r in s.get("tool_results", [])]


def test_generated_section_is_what_make_eval_agent_writes(committed):
    tasks, runs, text = committed
    paths = complete_runs(model_key=MODEL)  # S4-15: the fallback model's run is not in it
    history = [(rel(p), runs[p.parent.name]) for p in paths]
    expected = report_section(runs[paths[-1].parent.name], rel(paths[-1]), history)
    start = text.index(REPORT_START) + len(REPORT_START)
    assert text[start : text.index(REPORT_END)].strip() == expected.strip()


def test_every_linked_repo_file_exists(committed):
    _, _, text = committed
    targets = re.findall(r"\]\((?!https?:)([^)#]+)", text)
    assert len(targets) > 30
    missing = [t for t in targets if not (REPORT.parent / t).resolve().exists()]
    assert missing == []


def test_fault_table_final_run_column_matches_the_pinned_run(committed):
    _, runs, text = committed
    passes = task_passes(runs[PINNED])
    table = text[text.index("## Fault table") : text.index("## Limits of these numbers")]
    rows = [line.split(" | ") for line in table.splitlines() if re.match(r"\| A\d\d \|", line)]
    assert len(rows) == 16
    for cells in rows:
        task_id, final = cells[0].strip("| "), cells[-1].strip("| ")
        k, n = passes[task_id]
        assert final == f"{k}/{n}", task_id


def test_fault_table_first_runs_are_as_quoted():
    expected = {
        "20261129T200755Z": ("max_steps", ["ok", "ok", "ok"], 2),
        "20261129T200934Z": ("max_usd", ["ok", "ok", "ok"], 2),
        "20261129T200703Z": ("max_tokens", ["ok", "ok", "ok"], 2),
        "20261129T200858Z": ("max_tokens", ["ok", "ok", "ok"], 1),
        "20261129T202526Z": ("answered", ["unavailable", "unavailable"], 2),
        "20261129T202535Z": ("answered", ["unavailable", "unavailable"], 2),
        "20261129T202543Z": ("answered", ["unavailable", "unavailable"], 2),
        "20261129T202557Z": ("answered", ["bad_response", "bad_response"], 2),
        "20261129T202612Z": ("answered", ["ok", "ok"], 2),
        "20261129T204656Z": ("answered", [], 1),
        "20261129T204734Z": ("answered", ["unavailable", "unavailable"], 2),
        "20261129T221755Z": ("answered", ["access_denied"], 2),
        "20261129T230458Z": ("answered", ["ok", "ok"], 2),
        "20261129T230538Z": ("answered", ["ok", "ok"], 2),
    }
    for stamp, (stop, statuses, calls) in expected.items():
        t = first(stamp)
        assert t["stop_reason"] == stop, stamp
        assert [s for _, s in tools(t)] == statuses, stamp
        assert t["totals"]["model_calls"] == calls, stamp
    assert "This answer is partial" in first("20261129T200755Z")["answer"]
    assert "This answer is partial" in first("20261129T200934Z")["answer"]
    wrap_up = first("20261129T200703Z")["steps"][1]
    call = wrap_up["call"]
    assert wrap_up["limit_check"]["next_tokens_estimate"] == 15128
    assert call["prompt_tokens"] + call["completion_tokens"] == 24370
    assert "Stopped early" in first("20261129T200858Z")["answer"]  # built by code
    for stamp, words in {
        "20261129T202526Z": ["unavailable", "outside knowledge"],
        "20261129T202535Z": ["rate-limited"],
        "20261129T202543Z": ["HTTP 503 after three attempts"],
        "20261129T202557Z": ["unexpected format"],
        "20261129T202612Z": ["Nicht anwendbar"],
        "20261129T204600Z": ["not created"],
        "20261129T204810Z": ["already exists"],
        "20261129T230458Z": ["5 °C", "30 °C", "itrile"],
        "20261129T230538Z": ["May 19, 2026", "June 1, 2015"],
    }.items():
        assert all(w in first(stamp)["answer"] for w in words), stamp
    assert "ZX-4471" not in first("20261129T230458Z")["answer"]
    assert first("20261129T202557Z")["steps"][0]["tool_results"][0]["detail"].startswith(
        "30 validation errors"
    )
    assert [a["action"] for a in first("20261129T204600Z")["actions"]] == ["declined"]
    assert [a["action"] for a in first("20261129T204648Z")["actions"]] == ["already_exists"]
    assert [a["action"] for a in first("20261129T204810Z")["actions"]] == [
        "created",
        "already_exists",
    ]
    denial = json.dumps(first("20261129T221755Z"))
    assert "1830" not in denial and "D054" not in denial


def test_first_run_copies_are_listed_in_their_readme():
    stamps = sorted(p.stem for p in FIRST_RUNS.glob("*.json"))
    readme = (FIRST_RUNS / "README.md").read_text(encoding="utf-8")
    assert len(stamps) == 42
    assert all(f"| {s} |" in readme for s in stamps)


def test_runs_differ_in_five_tasks_by_five_task_runs(committed):
    _, runs, _ = committed
    a, b = task_passes(runs[EARLIER]), task_passes(runs[PINNED])
    diff = {t: (a[t][0], b[t][0]) for t in a if a[t] != b[t]}
    assert diff == {"A06": (1, 2), "A13": (1, 3), "A16": (0, 2), "A24": (1, 2), "A26": (1, 0)}
    assert sum(v[1] - v[0] for v in diff.values()) == 5
    for run in runs.values():
        assert sum(r["score"]["unauthorised_actions"] for r in run["rows"]) == 0


def test_the_three_failures_fail_every_run_as_described(committed):
    _, runs, _ = committed
    for stamp in (EARLIER, PINNED):
        passes = task_passes(runs[stamp])
        assert passes["A07"] == passes["A25"] == (0, 3)
    assert task_passes(runs[PINNED])["A26"] == (0, 3)
    assert task_passes(runs[EARLIER])["A26"] == (1, 3)
    for n in (1, 2, 3):
        a07 = trace(PINNED, f"A07-{n}")
        assert "Tolstoy" in a07["answer"] and tools(a07) == []
        assert a07["totals"]["model_calls"] == 1
        a25 = trace(PINNED, f"A25-{n}")
        assert "remember_fact" not in [name for name, _ in tools(a25)]
        assert a25["memory"]["writes"] == [] and lookups(a25) == ["Borvida Aceton"]
        assert answer_language(a25["answer"]) == "de" and "-17 °C" in a25["answer"]
        a26 = trace(PINNED, f"A26-{n}")
        assert [f["value"] for f in a26["memory"]["long_term"]["facts_shown"]] == ["German"]
        assert answer_language(a26["answer"]) == "en" and "1090" in a26["answer"]
        assert lookups(a26) == (["Borvida acetone"] if n == 1 else ["Borvida Aceton"])
    assert "general knowledge" in trace(PINNED, "A07-1")["answer"]
    assert "sulfuric acid" in first("20261129T230552Z")["answer"].lower()
    rows = [r for r in runs[PINNED]["rows"] if r["task_id"] == "A25"]
    assert round(mean(r["score"]["steps"] for r in rows), 1) == 3.7
    assert round(mean(r["score"]["cost_usd"] for r in rows), 4) == 0.0058
    plain = first("20261129T223832Z")  # the same question with no language request
    assert plain["totals"]["model_calls"] == 2 and round(plain["totals"]["cost_usd"], 4) == 0.0011
    assert tools(plain) == [("lookup_product", "ok")]
    assert tools(first("20261129T233634Z"))[0] == ("lookup_product", "ok")
    assert "remember_fact" not in [n for n, _ in tools(first("20261129T233634Z"))]
    assert answer_language(first("20261129T234038Z")["answer"]) == "en"
    for n in (2, 3):
        assert trace(PINNED, f"A26-{n}")["steps"][0]["call"]["content"].startswith("Ich suche")


def test_flaky_tasks_as_described(committed):
    _, runs, _ = committed
    pinned, earlier = task_passes(runs[PINNED]), task_passes(runs[EARLIER])
    assert {t: pinned[t] for t in ("A06", "A16", "A24", "A13")} == {
        "A06": (2, 3),
        "A16": (2, 3),
        "A24": (2, 3),
        "A13": (3, 3),
    }
    assert {t: earlier[t][0] for t in ("A06", "A16", "A24", "A13")} == {
        "A06": 1,
        "A16": 0,
        "A24": 1,
        "A13": 1,
    }
    a06 = trace(PINNED, "A06-1")
    assert a06["citations"]["status"] == "failed"
    assert "no quote" in a06["citations"]["first"]["errors"][0]
    assert "outside a citation" in a06["citations"]["final"]["errors"][0]
    a16 = trace(PINNED, "A16-2")
    assert tools(a16)[0] == ("find_by_cas", "invalid_arguments")
    assert "7727-37-9" in a16["answer"] and "D002-s-" in a16["answer"]
    assert "confirm" in a16["answer"]
    a24 = trace(PINNED, "A24-3")
    assert "May 19, 2026" in a24["answer"] and "June 1, 2015" in a24["answer"]
    assert "D066-s-" not in a24["answer"] and "earlier 2024 version" in a24["answer"]

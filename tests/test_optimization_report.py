"""The S4-21 optimization section (evals/optimization.py): estimates, the before / after table,
the gate rows and the verdict, counted by hand on the S4-20 fixture runs. No network, no model."""

import copy

import pytest

from evals.gate import Check
from evals.optimization import (
    CANDIDATES,
    END,
    START,
    OptimizationError,
    Runs,
    Spec,
    caching_saving_per_1000,
    change,
    estimates,
    figures,
    fmt_change,
    load_spec,
    section,
)
from tests.test_bench import fixture_run, record

NONE = Runs(None, None, None, None)


def spec(target: float = -0.30) -> Spec:
    return Spec(
        change="rerank 15 candidates instead of 30",
        target=target,
        implemented=("rerank_candidates",),
        rerank_candidates=15,
        before=Runs("evals/results/bench/before.json", None, "abc1234:evals/x.json", None),
        after=NONE,
    )


def after_run(factor: float) -> dict:
    """The fixture run with every sequential e2e and rerank time scaled by `factor`."""
    run = copy.deepcopy(fixture_run())
    run["settings"]["search"]["rerank_candidates"] = 15
    requests = []
    for r in run["requests"]:
        if r["phase"] == "sequential":
            a = r["answer"]
            p = r["trace"]["spans"][1]["attrs"]
            r = record(
                "sequential",
                r["run"],
                r["query_id"],
                r["client"]["e2e_s"] * factor,
                r["client"]["ttft_s"],
                a["cost_usd"],
                p["prompt_tokens"],
                p["completion_tokens"],
                r["trace"]["spans"][2]["duration_s"] * factor,
            )
        requests.append(r)
    run["requests"] = requests
    return run


def ok(name: str, value: str = "1/1", good: bool = True) -> Check:
    return Check(name, value, ">= 50.0%", good)


# the estimates


def test_the_rerank_estimate_is_linear_in_the_candidates():
    # sequential rerank per request (4.0 + 6.0 + 3.0 + 5.0) / 4 = 4.5 s; e2e mean 44 / 4 = 11 s
    est = estimates(fixture_run(), 15)["rerank_candidates"]
    assert est["saved"] == pytest.approx(4.5 * (1 - 15 / 30))
    assert est["of"] == pytest.approx(11.0)
    assert (est["old"], est["new"]) == (30, 15)


def test_the_caching_estimate_reads_the_first_prompt_from_the_cache_on_every_call():
    # one model call per request, so each saves 0.9 x its prompt x $0.10 per 1M:
    # prompts 10,000 + 6,000 + 20,000 + 8,000 + 12,000 = 56,000 over 5 requests
    expected = 1000 * 0.9 * 56_000 * 0.10 / 1e6 / 5
    assert caching_saving_per_1000(fixture_run()) == pytest.approx(expected)


def test_a_model_with_no_listed_price_gives_no_caching_estimate():
    run = fixture_run()
    run["prices"]["models"]["haiku-5.5"]["slug"] = "other/model"
    assert caching_saving_per_1000(run) is None


# the table


def test_change_and_its_sign():
    assert change(10.0, 6.5) == pytest.approx(-0.35)
    assert change(None, 1.0) is None and change(0.0, 1.0) is None
    assert fmt_change(-0.35) == "−35.0 %"
    assert fmt_change(0.124) == "+12.4 %"
    assert fmt_change(0.0) == "±0.0 %"


def test_figures_count_the_reranks_and_the_concurrent_timeouts_by_hand():
    f = figures(fixture_run())
    assert f["e2e_mean"] == pytest.approx(11.0)
    assert f["rerank_mean"] == pytest.approx(4.5)
    assert f["rerank_per_search"] == pytest.approx(4.5)  # one rerank per request
    assert f["searches_per_request"] == pytest.approx(1.0)
    assert f["per_1000_usd"] == pytest.approx(2.0)
    assert figures(None) == {}


def test_the_section_shows_before_and_after_and_a_met_target():
    s = spec()
    gates = {"stage 2": ([ok("a")], [ok("a")]), "stage 3": ([ok("b")], [ok("b")])}
    text = section(s, fixture_run(), after_run(0.6), gates)
    assert "| Sequential e2e, mean (headline) | 11.00 s | 6.60 s | −4.40 s | −40.0 % |" in text
    assert "| Rerank stage, mean per request | 4.50 s | 2.70 s | −1.80 s | −40.0 % |" in text
    assert "target was −30.0 %: **met**" in text
    assert "so the step is accepted" in text
    assert "| stage 2 | a | >= 50.0% | 1/1 OK | 1/1 OK |" in text
    assert "`evals/x.json` as committed at abc1234" in text


def test_a_gain_under_the_target_says_not_met():
    gates = {"stage 2": ([ok("a")], [ok("a")])}
    text = section(spec(), fixture_run(), after_run(0.8), gates)
    assert "−20.0 %" in text and "**not met**" in text


def test_a_failing_gate_is_shown_and_the_step_is_not_accepted():
    gates = {"stage 2": ([ok("a")], [ok("a", "0/1", good=False)])}
    text = section(spec(), fixture_run(), after_run(0.6), gates)
    assert "| stage 2 | a | >= 50.0% | 1/1 OK | 0/1 FAIL |" in text
    assert "**not accepted**" in text


def test_without_after_runs_the_section_says_not_measured():
    gates = {"stage 2": ([ok("a")], None), "stage 3": (None, None)}
    text = section(spec(), fixture_run(), None, gates)
    assert "| Sequential e2e, mean (headline) | 11.00 s | - | - | - |" in text
    assert "| stage 2 | a | >= 50.0% | 1/1 OK | - |" in text
    assert "not measured yet" in text


def test_the_plan_ranks_every_candidate_and_marks_the_implemented_one():
    text = section(spec(), fixture_run(), None, {})
    plan = [line for line in text.splitlines() if line.startswith("| ") and "|---" not in line]
    rows = [line for line in plan if line.split("|")[1].strip().isdigit()]
    assert len(rows) == len(CANDIDATES)
    implemented = [r for r in rows if r.rstrip(" |").endswith("yes")]
    assert len(implemented) == 1 and "Rerank fewer candidates (30 to 15)" in implemented[0]


# the spec and REPORT.md


def test_the_committed_spec_loads_and_names_the_s4_20_run(tmp_path):
    s = load_spec()
    assert s.before.bench == "evals/results/bench/20261213T152341Z.json"
    assert s.implemented == ("rerank_candidates",) and s.target == -0.30
    bad = tmp_path / "o.toml"
    bad.write_text('change = "x"\ntarget = -0.3\nrerank_candidates = 15\nimplemented = ["nope"]\n')
    with pytest.raises(OptimizationError, match="nope"):
        load_spec(bad)


def test_report_md_has_the_optimization_markers():
    from factory_docs.config import ROOT

    text = (ROOT / "REPORT.md").read_text(encoding="utf-8")
    assert text.count(START) == 1 and text.count(END) == 1
    assert text.index(START) < text.index(END)

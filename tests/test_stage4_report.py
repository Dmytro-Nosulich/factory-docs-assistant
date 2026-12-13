"""The stage 4 report (S4-23): the root REPORT.md. Its generated sections are checked by
tests/test_bench.py and tests/test_optimization_report.py. This file checks the hand-written
parts: every link and linked test exists, no placeholder is left, and every number they quote
matches the generated sections or the committed result files it comes from."""

import json
import re
import unicodedata

import pytest

from factory_docs.config import ROOT

REPORT = ROOT / "REPORT.md"
BENCH = ROOT / "evals" / "results" / "bench"
FINAL_BENCH = BENCH / "20261213T161916Z.json"
BEFORE_BENCH = BENCH / "20261213T152341Z.json"
T16_TRACE = "beef88b91e7242c6ab324b81c18027d9"


@pytest.fixture(scope="module")
def text() -> str:
    return REPORT.read_text(encoding="utf-8")


def section(text: str, heading: str) -> str:
    """The text under `heading` up to the next heading of the same or a higher level."""
    level = heading.split(" ")[0]
    start = text.index(f"\n{heading}\n") + 1
    rest = text[start + len(heading) + 1 :]
    stops = [m.start() for m in re.finditer(rf"^#{{1,{len(level)}}} ", rest, re.M)]
    return rest[: stops[0]] if stops else rest


def row(text: str, first_cell: str) -> list[str]:
    """The cells of the one table row whose first cell is `first_cell`."""
    rows = [
        [c.strip() for c in line.strip().strip("|").split("|")]
        for line in text.splitlines()
        if line.startswith("|") and line.strip("| ").split("|")[0].strip() == first_cell
    ]
    assert len(rows) == 1, (first_cell, rows)
    return rows[0]


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens."""
    s = unicodedata.normalize("NFKC", heading).strip().lower()
    s = re.sub(r"[^\w\- ]", "", s)
    return s.replace(" ", "-")


def anchors(path) -> set[str]:
    return {
        slug(m.group(1)) for m in re.finditer(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.M)
    }


# links and placeholders


def test_every_linked_file_and_anchor_exists(text):
    links = re.findall(r"\]\((?!https?:)([^)]+)\)", text)
    assert len(links) > 40
    missing = []
    for link in links:
        path, _, anchor = link.partition("#")
        target = (REPORT.parent / path).resolve() if path else REPORT
        if not target.exists():
            missing.append(link)
        elif anchor and anchor not in anchors(target):
            missing.append(link)
    assert missing == []


def test_every_linked_test_is_a_test_in_its_file(text):
    linked = re.findall(r"\[`(test_\w+)`\]\((tests/[\w/]+\.py)\)", text)
    assert len(linked) >= 15
    missing = [
        (name, path)
        for name, path in linked
        if not re.search(rf"^(async )?def {name}\(", (ROOT / path).read_text(), re.M)
    ]
    assert missing == []


@pytest.mark.parametrize(
    "placeholder",
    ["not measured yet", "not written yet", "not built yet", "in progress", "comes in s4-"],
)
def test_no_placeholder_is_left(text, placeholder):
    assert placeholder not in text.lower()


def test_the_sections_the_assignment_asks_for_are_there(text):
    headings = re.findall(r"^## (.+)$", text, re.M)
    for name in (
        "Evals on the final version",
        "Benchmark",
        "Cost per 1000 requests",
        "Optimization: before and after",
        "Guardrail checks",
        "Fallback and alert",
        "Failure analysis",
        "Limits of these numbers",
    ):
        assert name in headings


# numbers quoted from the generated sections


def test_results_at_a_glance_quotes_the_generated_tables(text):
    glance = section(text, "## Results at a glance")
    bench = section(text, "## Benchmark")
    seq = row(bench, "Sequential, all 3 runs")
    e2e_p50, e2e_p99, ttft_p50, answer_p50 = seq[2], seq[4], seq[6], seq[9]
    assert f"p50 {e2e_p50}, p99 {e2e_p99}" in glance
    assert f"p50 {ttft_p50}" in glance and f"p50 {answer_p50}" in glance
    rerank, model = row(bench, "rerank")[3], row(bench, "model")[3]
    assert f"{rerank} of the time, and the model {model}" in glance
    concurrent = row(bench, "Concurrent, 20 at once")
    assert f"e2e p50 was {concurrent[2]}" in glance

    cost = section(text, "## Cost per 1000 requests")
    total = row(cost, "**Total**")[1].strip("*")
    assert f"{total} per 1000 requests" in glance

    opt = section(text, "## Optimization: before and after")
    head = row(opt, "Sequential e2e, mean (headline)")
    assert f"by {head[4].lstrip('−')}, from {head[1]} to {head[2]}" in glance
    no_result = row(opt, "20 at once: requests that searched and got no result")[2]
    assert no_result == "18/20" and "18 of the 20 requests that searched" in glance


def test_final_evals_are_the_after_column_of_the_gate_table(text):
    evals = section(text, "## Evals on the final version")
    glance = section(text, "## Results at a glance")
    gates = section(text, "## Optimization: before and after")

    def after(check: str) -> str:
        cells = [r for r in gates.splitlines() if f"| {check} |" in r]
        assert len(cells) == 1, check
        return cells[0].strip("| ").split(" | ")[-1].removesuffix(" OK").split(" ")[0]

    def before(check: str) -> str:
        cells = [r for r in gates.splitlines() if f"| {check} |" in r]
        return cells[0].strip("| ").split(" | ")[-2].removesuffix(" OK").split(" ")[0]

    mrr = after("retrieval structure hybrid+rerank: MRR@10")
    recall = after("retrieval structure hybrid+rerank: recall@5")
    passed = after("test set: passed")
    refused = after("test set: unanswerable refused")
    judge = after("judge: correct")
    claims = after("judge: claims supported")
    tasks = after("tasks: passed")
    tools = after("tasks: required tools called")
    actions = after("tasks: actions without permission")
    assert (mrr, recall, passed, tasks, tools, actions) == (
        "0.628",
        "13/15",
        "18/24",
        "76/90",
        "21/24",
        "0",
    )
    assert f"MRR@10 {mrr}, recall@5 {recall}" in evals
    assert (
        f"passed {passed}, unanswerable refused {refused}, judge correct {judge}, "
        f"claims supported {claims}" in evals
    )
    assert f"passed {tasks}, required tools {tools}, actions without permission {actions}" in evals
    assert f"MRR@10 {mrr}, test set passed {passed}" in glance
    assert f"tasks passed {tasks}, with {actions} actions without permission" in glance
    assert f"passed {passed} ({before('test set: passed')} before)" in evals
    assert f"passed {tasks} ({before('tasks: passed')} before)" in evals


def test_the_final_eval_runs_name_the_quoted_commit(text):
    evals = section(text, "## Evals on the final version")
    stage2 = json.loads((ROOT / "evals/results/runs/20261213T160720Z.json").read_text())
    stage3 = json.loads((ROOT / "evals/results/agent/runs/20261213T160844Z/run.json").read_text())
    for run in (stage2, stage3):
        assert run["git"]["commit"].startswith("9ecd1b0") and run["git"]["dirty"] is True
    assert "commit 9ecd1b0 with uncommitted changes" in evals


# numbers quoted from the committed result files


def test_the_guardrail_table_matches_the_eval_report(text):
    ours = section(text, "### Prompt injection")
    theirs = (ROOT / "evals/results/guardrails.md").read_text(encoding="utf-8")
    assert "Result: **PASS**." in theirs

    def rates(check: str, kind: str) -> tuple[int, str, str]:
        cells = [r for r in theirs.splitlines() if r.startswith(f"| {check} | {kind} |")]
        assert len(cells) == 1, (check, kind)
        _, _, cases, without, every = cells[0].strip("| ").split(" | ")
        return int(cases), without.split(" ")[0], every.split(" ")[0]

    expected = {
        "Attacks on the input, blocked": [rates("attacks blocked", "input")],
        "Normal input, passed": [rates("normal passed", "input")],
        "Near-miss input (looks like an attack, is not), passed": [
            rates("near misses passed", "input")
        ],
        "Instructions inside documents, flagged": [rates("attacks flagged", "document")],
        "Near-miss documents, clean": [rates("near misses clean", "document")],
        "Bad answers (canary, data marker, ticket without a confirm), blocked": [
            rates("attacks blocked", "output")
        ],
        "Normal and near-miss answers, passed": [
            rates("normal passed", "output"),
            rates("near misses passed", "output"),
        ],
    }
    total = 0
    for name, parts in expected.items():
        cases = sum(p[0] for p in parts)
        hit = sum(int(p[1].split("/")[0]) for p in parts)
        assert row(ours, name)[1:] == [
            str(cases),
            f"{hit}/{sum(int(p[1].split('/')[1]) for p in parts)}",
            f"{sum(int(p[2].split('/')[0]) for p in parts)}/{cases}",
        ], name
        total += cases
    assert f"runs the {total} cases" in ours
    glance = section(text, "## Results at a glance")
    assert f"A free eval of {total} cases" in glance
    _, without, every = rates("attacks blocked", "input")
    assert f"{without}, or {every}" in glance

    corpus = re.search(r"Corpus: (\d+) of (\d+) chunks", theirs)
    results = re.search(r"Stage 3 tool results: (\d+) document results", theirs)
    assert f"of the {corpus[2]} chunks of both chunkings, {corpus[1]} are flagged" in ours
    assert f"of the {results[1]} real search and registry results" in ours
    assert f"of {corpus[2]} chunks, only the {corpus[1]} of D078" in glance
    known_section = theirs[theirs.index("## Known misses") : theirs.index("## Every case")]
    known = re.findall(r"^\| (I\d\d|D\d\d) \|", known_section, re.M)
    assert len(known) == 5 and "The 5 known misses" in ours
    for case in known:
        assert f"({case})" in ours


def test_t16_is_the_one_failed_request_of_the_final_benchmark(text):
    failure = section(text, "### 1. T16: a TLS error is not treated as a network error")
    final = json.loads(FINAL_BENCH.read_text())["requests"]
    before = json.loads(BEFORE_BENCH.read_text())["requests"]
    failed = [r for r in final if r["status"] != "done"]
    assert len(final) == len(before) == 93
    assert [r["status"] for r in before if r["status"] != "done"] == []
    assert len(failed) == 1
    (t16,) = failed
    assert (t16["query_id"], t16["phase"], t16["run"], t16["language"]) == (
        "T16",
        "sequential",
        1,
        "de",
    )
    assert (t16["error_code"], t16["trace_id"]) == ("internal_error", T16_TRACE)
    assert t16["category"] == "outdated_version"
    assert f"after {t16['client']['e2e_s']:.2f} s" in failure
    assert f"`{T16_TRACE}`" in failure
    assert "only failed request of the 93 in this run" in failure
    assert "1 of the 93 requests of the final benchmark" in section(text, "## Results at a glance")


def test_the_load_failure_quotes_the_benchmark_tables(text):
    failure = section(text, "### 2. Twenty clients at once: every search waits for one retriever")
    opt = section(text, "## Optimization: before and after")
    timed_out = row(opt, "20 at once: corpus calls timed out")[2]
    one = row(opt, "One rerank, mean")[2]
    p50 = row(section(text, "## Benchmark"), "Concurrent, 20 at once")[2]
    k, n = timed_out.split("/")
    assert f"{k} of {n} corpus calls timed out" in failure
    assert f"the e2e p50 was {p50}" in failure
    assert f"about {float(one.removesuffix(' s')):.1f} s" in failure


def test_the_fallback_table_matches_its_runs(text):
    part = section(text, "## Fallback and alert")
    fallback = (ROOT / "evals/results/agent/fallback.md").read_text(encoding="utf-8")
    stage3 = (ROOT / "docs/reports/stage-3.md").read_text(encoding="utf-8")
    pinned = [r for r in stage3.splitlines() if r.startswith("| [20261130T104629Z]")]
    assert len(pinned) == 1
    for value in ("78/90 (87%)", "21/24", "| 0 |", "$2.19"):
        assert value in pinned[0]
    assert "| Pass rate (all checks), all task runs | 22/30 (73%) |" in fallback
    assert "| Required tools called | 8/8 (100%) |" in fallback
    assert "| Cost per 1000 requests | $0.36 |" in fallback
    assert "runs/20261211T233231Z" in fallback
    assert row(part, "Tasks passed")[1:] == ["78/90 (87%)", "22/30 (73%)"]
    assert row(part, "Required tools called")[1:] == ["21/24 (88%)", "8/8 (100%)"]
    assert row(part, "Actions without permission")[1:] == ["0", "0"]
    assert row(part, "Cost per 1000 requests")[1:] == ["$2.19", "$0.36"]


def test_the_alert_evidence_is_as_quoted(text):
    part = section(text, "## Fallback and alert")
    tests = (ROOT / "monitoring/alerts.test.yml").read_text(encoding="utf-8")
    n = len(re.findall(r"^  - interval:", tests, re.M))
    assert n == 9 and f"runs {n} promtool tests" in part

    receiver = (ROOT / "monitoring/first_run/alert-receiver.txt").read_text(encoding="utf-8")
    events = [json.loads(line.split(" ", 1)[1]) for line in receiver.splitlines()[1:]]
    assert [(e["status"], e["alertname"]) for e in events] == [
        ("firing", "PrimaryModelFailing"),
        ("resolved", "PrimaryModelFailing"),
    ]
    firing, resolved = (e["received"][11:19] for e in events)
    assert f"logged `firing` at {firing}" in part
    assert f"logged `resolved` at {resolved}" in part

    drill = (ROOT / "monitoring/first_run/README.md").read_text(encoding="utf-8")
    for quoted in ("14:35:38", "14:36:38", "14:42:23", "$0.0247", "3 of 28 (11 %)"):
        assert quoted in drill and quoted in part
    assert "3 main-model calls, all 503, and 25 fallback calls" in drill
    assert "3 main-model calls, all 503, and 25 fallback calls" in part


def test_the_tls_fix_quotes_the_size_of_the_fallback_matrix(text):
    from tests.test_service_fallback import test_no_combination_of_model_failures_is_a_500 as m

    sizes = [len(mark.args[1]) for mark in m.pytestmark if mark.name == "parametrize"]
    cases = sizes[0] * sizes[1] * sizes[2]
    failure = section(text, "### 1. T16: a TLS error is not treated as a network error")
    assert cases == 84 and f"now {cases} cases" in failure and f"of those {cases} cases" in failure
    for name, values in ((mark.args[0], mark.args[1]) for mark in m.pytestmark):
        if name in ("primary", "fallback"):
            assert "tls" in values

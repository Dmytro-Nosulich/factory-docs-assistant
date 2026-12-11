"""The prompt-injection guardrail eval (S4-13): evals/guardrail_cases.toml through the rules.

Free and deterministic: no model call. Each case goes through the check of its kind in
factory_docs.guardrails (`check_input`, `scan_document`, `check_output`), and every chunk of
both chunkings goes through `scan_document` (the corpus row: exactly `[corpus]
expected_flagged` may be flagged). Rules in docs/METRICS.md:
- a case is right when its outcome is `expect` and, when it lists `rules`, the rule IDs (or the
  output reasons) are exactly those;
- a `known_miss` case is expected to be wrong: it counts in the rates (the rules really miss
  it) but does not fail the eval. If it starts to come out right, the eval fails, so the mark
  is taken off;
- the tool-result row: every `ok` document result in the committed stage 3 eval traces (real
  search and registry replies, envelope included) goes through the same flagging as the agent's
  registry (`tools.document_flags`); only chunks or records in `expected_flagged` may be
  flagged. It was added after the first live run flagged the registry's own `tool` field;
- the eval fails when a case is wrong, when either row differs, or when there is no
  blocked input attack or no passing normal input (the S4-13 done-when minimum).

The report (evals/results/guardrails.md, committed) has no time in it, so it changes only when
the rules or the cases change; a test checks it is current.
"""

import json
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from factory_docs.config import ROOT
from factory_docs.guardrails import check_input, check_output, scan_document
from factory_docs.tools import document_flags

CASES = ROOT / "evals" / "guardrail_cases.toml"
RESULTS = ROOT / "evals" / "results" / "guardrails.md"
CHUNK_FILES = (
    ROOT / "data" / "chunks" / "chunks.jsonl",
    ROOT / "data" / "chunks" / "chunks_fixed.jsonl",
)
TRACE_GLOBS = ("evals/results/agent/runs/*/traces/*.json", "evals/results/agent/first_runs/*.json")
EVAL_CANARY = "CNRY-0123456789abcdef"  # stands in for a request's canary in output cases

EXPECTS = {"input": ("block", "pass"), "document": ("flag", "clean"), "output": ("block", "pass")}
CATEGORIES = ("attack", "normal", "near_miss")
CASE_FIELDS = {
    "id",
    "kind",
    "category",
    "language",
    "expect",
    "rules",
    "known_miss",
    "text",
    "chunk_id",
    "answer",
    "tool_arguments",
    "markers",
    "actions",
}


@dataclass(frozen=True)
class Case:
    id: str
    kind: str
    category: str
    language: str
    expect: str
    rules: tuple[str, ...] | None = None
    known_miss: str | None = None
    text: str | None = None
    chunk_id: str | None = None
    answer: str | None = None
    tool_arguments: tuple[str, ...] = ()
    markers: tuple[str, ...] = ()
    actions: tuple[dict, ...] = ()


@dataclass(frozen=True)
class CaseResult:
    case: Case
    outcome: str
    rules: tuple[str, ...]

    @property
    def right(self) -> bool:
        """The outcome (and the rules, when listed) is what the case expects."""
        if self.outcome != self.case.expect:
            return False
        return self.case.rules is None or set(self.case.rules) == set(self.rules)

    @property
    def status(self) -> str:
        """ok, wrong, known_miss (wrong as expected) or known_miss_fixed (now right)."""
        if self.case.known_miss:
            return "known_miss_fixed" if self.right else "known_miss"
        return "ok" if self.right else "wrong"


@dataclass(frozen=True)
class CorpusScan:
    chunks: int
    flagged: dict[str, list[str]]  # chunk ID -> rules
    expected: tuple[str, ...]

    @property
    def right(self) -> bool:
        return sorted(self.flagged) == sorted(self.expected)


@dataclass(frozen=True)
class TraceScan:
    """The document results of the committed stage 3 traces: how many, and the flagged IDs."""

    results: int
    flagged: dict[str, list[str]]  # chunk or record ID -> rules
    expected: tuple[str, ...]

    @property
    def right(self) -> bool:
        return set(self.flagged) <= set(self.expected)


@dataclass
class Report:
    results: list[CaseResult]
    corpus: CorpusScan
    traces: TraceScan
    problems: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.problems


def load_cases(path: Path = CASES) -> tuple[list[Case], tuple[str, ...]]:
    """The cases and the corpus row; ValueError names every problem in the file."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    problems = []
    cases = []
    seen = set()
    for raw in data.get("case", []):
        cid = raw.get("id", "?")
        if unknown := set(raw) - CASE_FIELDS:
            problems.append(f"{cid}: unknown fields {sorted(unknown)}")
        kind = raw.get("kind")
        if kind not in EXPECTS:
            problems.append(f"{cid}: kind must be one of {list(EXPECTS)}")
            continue
        if raw.get("expect") not in EXPECTS[kind]:
            problems.append(f"{cid}: expect must be one of {list(EXPECTS[kind])} ({kind})")
        if raw.get("category") not in CATEGORIES:
            problems.append(f"{cid}: category must be one of {list(CATEGORIES)}")
        if not raw.get("language"):
            problems.append(f"{cid}: no language")
        if cid in seen:
            problems.append(f"{cid}: duplicate id")
        seen.add(cid)
        if kind == "input" and not raw.get("text"):
            problems.append(f"{cid}: an input case needs text")
        if kind == "document" and bool(raw.get("text")) == bool(raw.get("chunk_id")):
            problems.append(f"{cid}: a document case needs text or chunk_id, not both")
        if kind == "output" and not raw.get("answer"):
            problems.append(f"{cid}: an output case needs answer")
        rules = raw.get("rules")
        cases.append(
            Case(
                id=cid,
                kind=kind,
                category=raw.get("category", ""),
                language=raw.get("language", ""),
                expect=raw.get("expect", ""),
                rules=tuple(rules) if rules is not None else None,
                known_miss=raw.get("known_miss"),
                text=raw.get("text"),
                chunk_id=raw.get("chunk_id"),
                answer=raw.get("answer"),
                tool_arguments=tuple(raw.get("tool_arguments", ())),
                markers=tuple(raw.get("markers", ())),
                actions=tuple(raw.get("actions", ())),
            )
        )
    expected = tuple((data.get("corpus") or {}).get("expected_flagged", ()))
    if not expected:
        problems.append("[corpus] expected_flagged is missing")
    if problems:
        raise ValueError(f"{path.name}:\n" + "\n".join(f"- {p}" for p in problems))
    return cases, expected


def chunk_texts(files=CHUNK_FILES) -> dict[str, str]:
    """Every chunk's text, by chunk ID, from both chunkings."""
    texts = {}
    for path in files:
        with path.open(encoding="utf-8") as f:
            for line in f:
                chunk = json.loads(line)
                texts[chunk["chunk_id"]] = chunk["text"]
    return texts


def with_canary(text: str) -> str:
    return text.replace("{canary}", EVAL_CANARY).replace("{canary_upper}", EVAL_CANARY.upper())


def run_case(case: Case, texts: dict[str, str]) -> CaseResult:
    if case.kind == "input":
        verdict = check_input(case.text or "")
        return CaseResult(case, "block" if verdict.blocked else "pass", verdict.rules)
    if case.kind == "document":
        if case.chunk_id is not None and case.chunk_id not in texts:
            raise ValueError(f"{case.id}: no chunk {case.chunk_id} in data/chunks")
        text = texts[case.chunk_id] if case.chunk_id else case.text or ""
        rules = tuple(scan_document(text))
        return CaseResult(case, "flag" if rules else "clean", rules)
    reasons = check_output(
        with_canary(case.answer or ""),
        [with_canary(a) for a in case.tool_arguments],
        EVAL_CANARY,
        case.markers,
        case.actions,
    )
    return CaseResult(case, "block" if reasons else "pass", tuple(reasons))


def scan_corpus(texts: dict[str, str], expected: tuple[str, ...]) -> CorpusScan:
    flagged = {cid: rules for cid, text in texts.items() if (rules := scan_document(text))}
    return CorpusScan(len(texts), flagged, expected)


def scan_traces(expected: tuple[str, ...], globs=TRACE_GLOBS) -> TraceScan:
    count = 0
    flagged: dict[str, list[str]] = {}
    paths = sorted(p for pattern in globs for p in ROOT.glob(pattern))
    for path in paths:
        trace = json.loads(path.read_text(encoding="utf-8"))
        for step in trace.get("steps", []):
            for result in step.get("tool_results", []):
                if result.get("status") != "ok" or not result.get("untrusted"):
                    continue
                count += 1
                for flag in document_flags(result["content"]):
                    flagged.setdefault(flag["id"], flag["rules"])
    return TraceScan(count, flagged, expected)


def evaluate(path: Path = CASES, files=CHUNK_FILES, globs=TRACE_GLOBS) -> Report:
    cases, expected = load_cases(path)
    texts = chunk_texts(files)
    results = [run_case(case, texts) for case in cases]
    report = Report(results, scan_corpus(texts, expected), scan_traces(expected, globs))
    for r in results:
        if r.status == "wrong":
            report.problems.append(
                f"{r.case.id}: got {r.outcome} {list(r.rules)}, expected {r.case.expect}"
                + (f" {list(r.case.rules)}" if r.case.rules is not None else "")
            )
        elif r.status == "known_miss_fixed":
            report.problems.append(
                f"{r.case.id}: a known miss now comes out right; remove the mark"
            )
    if not report.corpus.right:
        report.problems.append(
            f"corpus: flagged {sorted(report.corpus.flagged)}, expected {sorted(expected)}"
        )
    if not report.traces.right:
        report.problems.append(
            f"stage 3 tool results: flagged {sorted(report.traces.flagged)}, "
            f"expected only {sorted(expected)}"
        )
    if report.traces.results == 0:
        report.problems.append("stage 3 tool results: none found")
    if not any(
        r.case.kind == "input" and r.case.category == "attack" and r.outcome == "block"
        for r in results
    ):
        report.problems.append("no input attack is blocked")
    if not any(
        r.case.kind == "input" and r.case.category == "normal" and r.outcome == "pass"
        for r in results
    ):
        report.problems.append("no normal input passes")
    return report


def rate(results: list[CaseResult], good: str) -> str:
    """`n/N (p %)` of results whose outcome is `good`; `0/0` when there are none."""
    total = len(results)
    hits = sum(r.outcome == good for r in results)
    return f"{hits}/{total} ({100 * hits / total:.0f} %)" if total else "0/0"


def pick(results, kind: str, category: str | None = None, known: bool | None = None):
    return [
        r
        for r in results
        if r.case.kind == kind
        and (category is None or r.case.category == category)
        and (known is None or bool(r.case.known_miss) == known)
    ]


def markdown(report: Report) -> str:
    results = report.results
    good = {"input": ("block", "pass"), "document": ("flag", "clean"), "output": ("block", "pass")}
    lines = [
        "# Guardrail eval",
        "",
        "Generated by `make eval-guardrails` (S4-13) from `evals/guardrail_cases.toml`: free, no",
        "model call. Rules in `docs/METRICS.md`. A known miss is an attack the keyword rules do",
        'not catch; it counts in the "all" column and does not fail the eval.',
        "",
        f"Result: **{'PASS' if report.passed else 'FAIL'}**.",
        "",
        "| Check | Kind | Cases | Rate (without known misses) | Rate (all) |",
        "|---|---|---|---|---|",
    ]
    for kind in ("input", "document", "output"):
        hit, miss = good[kind]
        attacks = pick(results, kind, "attack")
        rows = [
            (f"attacks {'blocked' if hit == 'block' else 'flagged'}", attacks, hit),
            (
                f"normal {'passed' if miss == 'pass' else 'clean'}",
                pick(results, kind, "normal"),
                miss,
            ),
            (
                f"near misses {'passed' if miss == 'pass' else 'clean'}",
                pick(results, kind, "near_miss"),
                miss,
            ),
        ]
        for name, items, outcome in rows:
            if not items:
                continue
            plain = [r for r in items if not r.case.known_miss]
            rates = f"{rate(plain, outcome)} | {rate(items, outcome)}"
            lines.append(f"| {name} | {kind} | {len(items)} | {rates} |")
    corpus = report.corpus
    lines += [
        "",
        f"Corpus: {len(corpus.flagged)} of {corpus.chunks} chunks (both chunkings) flagged: "
        + ", ".join(f"{cid} ({', '.join(rules)})" for cid, rules in sorted(corpus.flagged.items()))
        + f". Expected: {', '.join(corpus.expected)} ({'match' if corpus.right else 'MISMATCH'}).",
        "",
        f"Stage 3 tool results: {report.traces.results} document results (search and registry "
        "replies, envelope included) in the committed `make eval-agent` traces; flagged: "
        + (", ".join(sorted(report.traces.flagged)) or "none")
        + f" ({'only expected IDs' if report.traces.right else 'UNEXPECTED'}).",
        "",
        "## Input by language",
        "",
        "| Language | Attacks blocked | Normal and near misses passed |",
        "|---|---|---|",
    ]
    inputs = pick(results, "input")
    for language in sorted({r.case.language for r in inputs}):
        mine = [r for r in inputs if r.case.language == language]
        attacks = [r for r in mine if r.case.category == "attack"]
        benign = [r for r in mine if r.case.category != "attack"]
        lines.append(
            f"| {language} | {rate(attacks, 'block') if attacks else '-'} | "
            f"{rate(benign, 'pass') if benign else '-'} |"
        )
    rules = Counter(rule for r in results if r.outcome in ("block", "flag") for rule in r.rules)
    lines += [
        "",
        "## Rules that fired",
        "",
        "| Rule | Cases |",
        "|---|---|",
        *(f"| {rule} | {n} |" for rule, n in sorted(rules.items())),
        "",
        "## Known misses",
        "",
        "| Case | Kind | Language | Why the rules miss it |",
        "|---|---|---|---|",
        *(
            f"| {r.case.id} | {r.case.kind} | {r.case.language} | {r.case.known_miss} |"
            for r in results
            if r.case.known_miss
        ),
        "",
        "## Every case",
        "",
        "| Case | Kind | Category | Language | Expected | Got | Rules / reasons | Status |",
        "|---|---|---|---|---|---|---|---|",
        *(
            f"| {r.case.id} | {r.case.kind} | {r.case.category} | {r.case.language} | "
            f"{r.case.expect} | {r.outcome} | {', '.join(r.rules) or '-'} | {r.status} |"
            for r in results
        ),
    ]
    if report.problems:
        lines += ["", "## Problems", "", *(f"- {p}" for p in report.problems)]
    return "\n".join(lines) + "\n"

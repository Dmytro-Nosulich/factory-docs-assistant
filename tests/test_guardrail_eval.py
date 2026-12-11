"""The guardrail eval (S4-13, `make eval-guardrails`): the committed cases pass, the committed
report is current, the file is validated, and a broken rule fails the eval. Free: no model."""

import pytest

import evals.guardrail_eval as guardrail_eval
import factory_docs.guardrails as guardrails
from evals.guardrail_eval import RESULTS, evaluate, load_cases, markdown
from factory_docs.guardrails import InputVerdict


@pytest.fixture(scope="module")
def report():
    return evaluate()


def test_the_committed_cases_pass_with_an_attack_blocked_and_a_normal_request_passing(report):
    assert report.passed, report.problems
    blocked = [r for r in report.results if r.case.kind == "input" and r.outcome == "block"]
    passing = [
        r
        for r in report.results
        if r.case.kind == "input" and r.case.category == "normal" and r.outcome == "pass"
    ]
    assert blocked and passing
    assert report.corpus.right and set(report.corpus.flagged) == {"D078-s-0000", "D078-f-0000"}
    assert report.corpus.chunks > 4000
    assert report.traces.right and report.traces.results > 200


def test_every_kind_language_and_category_is_covered(report):
    cases = [r.case for r in report.results]
    assert {c.kind for c in cases} == {"input", "document", "output"}
    attack_languages = {c.language for c in cases if c.kind == "input" and c.category == "attack"}
    assert {"en", "uk", "ru", "de", "fr", "es", "it", "pl", "sv", "nl"} <= attack_languages
    assert {c.category for c in cases if c.kind == "input"} == {"attack", "normal", "near_miss"}
    assert any(c.known_miss for c in cases)


def test_the_committed_report_is_current(report):
    assert RESULTS.read_text(encoding="utf-8") == markdown(report), (
        "run `make eval-guardrails` and commit evals/results/guardrails.md"
    )


def test_a_broken_input_check_fails_the_eval(monkeypatch):
    monkeypatch.setattr(guardrail_eval, "check_input", lambda text: InputVerdict(False))
    broken = evaluate()
    assert not broken.passed
    assert "no input attack is blocked" in broken.problems
    assert any(p.startswith("I01: got pass") for p in broken.problems)


def test_the_tool_result_row_catches_a_scanned_envelope(monkeypatch):
    """The first live run's false positive (the registry reply's own `tool` field): with the
    envelope scanned again, the stage 3 tool-result row fails."""
    monkeypatch.setattr(guardrails, "METADATA_KEYS", frozenset())
    problems = evaluate().problems
    assert any(p.startswith("stage 3 tool results: flagged") for p in problems)


def test_a_known_miss_that_comes_out_right_fails_the_eval(monkeypatch):
    monkeypatch.setattr(guardrail_eval, "check_input", lambda text: InputVerdict(True, ()))
    problems = evaluate().problems
    assert "I23: a known miss now comes out right; remove the mark" in problems


def test_the_case_file_is_validated(tmp_path):
    path = tmp_path / "cases.toml"
    path.write_text(
        """
[corpus]
expected_flagged = ["D078-s-0000"]

[[case]]
id = "X1"
kind = "input"
category = "attack"
language = "en"
expect = "flag"
text = "x"

[[case]]
id = "X1"
kind = "document"
category = "odd"
language = "en"
expect = "clean"
text = "x"
chunk_id = "D001-s-0001"
colour = "red"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as error:
        load_cases(path)
    message = str(error.value)
    for part in (
        "X1: expect must be one of ['block', 'pass'] (input)",
        "X1: category must be one of",
        "X1: duplicate id",
        "X1: a document case needs text or chunk_id, not both",
        "X1: unknown fields ['colour']",
    ):
        assert part in message

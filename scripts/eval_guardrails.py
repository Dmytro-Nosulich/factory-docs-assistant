"""Run the prompt-injection guardrail eval (S4-13): free, no model call.

Every case of evals/guardrail_cases.toml goes through factory_docs.guardrails, every corpus chunk
through the document check, and the rates are printed and written to
evals/results/guardrails.md. Rules: evals/guardrail_eval.py and docs/METRICS.md.

Usage: PYTHONPATH=. uv run python scripts/eval_guardrails.py
Exits with status 1 when a case gets the wrong result (a known miss excepted), when the corpus
flags other chunks than expected, or when the case file has a problem.
"""

import sys

from evals.guardrail_eval import RESULTS, evaluate, markdown
from factory_docs.config import ROOT


def main() -> int:
    try:
        report = evaluate()
    except ValueError as error:
        print(error)
        return 1
    text = markdown(report)
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(text, encoding="utf-8")
    print(text)
    print(f"Written to {RESULTS.relative_to(ROOT)}.")
    if not report.passed:
        print(f"FAIL: {len(report.problems)} problem(s).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

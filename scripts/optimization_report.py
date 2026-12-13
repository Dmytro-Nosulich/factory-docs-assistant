"""Write the "Optimization: before and after" section of REPORT.md (S4-21): `make
optimization-report`; free, no model call.

Reads the runs `evals/optimization.toml` names (two benchmark runs, the stage 2 test-set runs and
retrieval results, the stage 3 task-set runs), checks each side against the `[eval_gate]` and
`[agent_gate]` thresholds in config.toml as `make eval-gate` and `make agent-gate` do (the
stage 3 runs rescored with the current task file), and rewrites the section between its markers
(evals/optimization.py). A side with no runs yet shows "-". Rules: docs/METRICS.md
"Optimization (stage 4)".
Usage: PYTHONPATH=. uv run python scripts/optimization_report.py
"""

import json

from evals.agent_gate import RUN_FILE
from evals.agent_gate import evaluate as agent_evaluate
from evals.agent_runner import rescore
from evals.bench import load_run
from evals.gate import Check, GateError
from evals.gate import evaluate as rag_evaluate
from evals.optimization import END, START, OptimizationError, Runs, load_spec, read_text, section
from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.config import ROOT, Config, load_config
from factory_docs.retrieval_eval import update_section

REPORT = ROOT / "REPORT.md"


def rag_checks(runs: Runs, config: Config) -> list[Check] | None:
    if not (runs.rag_run and runs.retrieval):
        return None
    run = json.loads(read_text(runs.rag_run))
    retrieval = json.loads(read_text(runs.retrieval))
    return rag_evaluate(retrieval, run, config.eval_gate)


def agent_checks(runs: Runs, config: Config) -> list[Check] | None:
    if not runs.agent_run:
        return None
    run = json.loads(read_text(f"{runs.agent_run}/{RUN_FILE}"))
    return agent_evaluate(rescore(run, load_agent_tasks(config)), config.agent_gate)


def main() -> None:
    config = load_config()
    try:
        spec = load_spec()
        if not spec.before.bench:
            raise OptimizationError("evals/optimization.toml names no before benchmark")
        before = load_run(ROOT / spec.before.bench)
        after = load_run(ROOT / spec.after.bench) if spec.after.bench else None
        gates = {
            "stage 2": (rag_checks(spec.before, config), rag_checks(spec.after, config)),
            "stage 3": (agent_checks(spec.before, config), agent_checks(spec.after, config)),
        }
        text = section(spec, before, after, gates)
    except (OptimizationError, GateError) as e:
        raise SystemExit(f"Optimization report: {e}") from e
    update_section(REPORT, text, START, END)
    print(text)
    print(f"\n{REPORT.relative_to(ROOT)}: the optimization section was rewritten")


if __name__ == "__main__":
    main()

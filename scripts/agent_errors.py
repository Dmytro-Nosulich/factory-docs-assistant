"""Print every failed task run of a `make eval-agent` run, for the stage 3 failure analysis (S3-16).

For each one: the question, the failed checks, and per request the model steps with the tools
they called (arguments and statuses), the stop reason, the citation status, the memory shown and
written, the detected answer language and the start of the answer. Then, for every failing task,
how often it passed in each complete run. The checks are the current task file's, applied to the
saved traces (as `make eval-agent REPORT=1` does).
Reads only saved results: no model calls, no files written.
Usage: PYTHONPATH=. uv run python scripts/agent_errors.py [--run DIR]
  --run  a run folder in evals/results/agent/runs/; default the newest complete run
"""

import argparse
import json
from pathlib import Path

from evals.agent_errors import RunPasses, format_failures, load_traces, task_passes
from evals.agent_runner import RUN_FILE, complete_runs, latest_complete, rel, rescore
from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.config import ROOT, load_config


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run", type=Path, help="run folder (default: the newest complete run)")
    args = parser.parse_args()
    config = load_config()
    model = config.agent.model  # S4-15: a fallback model's run is not listed
    path = (args.run / RUN_FILE) if args.run else latest_complete(model_key=model)
    if not path.exists():
        raise SystemExit(f"no {RUN_FILE} in {args.run}")
    tasks = load_agent_tasks(config)
    run = rescore(json.loads(path.read_text(encoding="utf-8")), tasks)
    history = [
        RunPasses(p.parent.name, task_passes(rescore(json.loads(p.read_text("utf-8")), tasks)))
        for p in complete_runs(model_key=model)
    ]
    traces = load_traces(run, lambda trace: (ROOT / trace).read_text(encoding="utf-8"))
    questions = {t.id: t.question for t in tasks}
    print(format_failures(run, rel(path), questions, traces, history), end="")


if __name__ == "__main__":
    main()

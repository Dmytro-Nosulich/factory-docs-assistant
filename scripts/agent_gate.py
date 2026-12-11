"""Fail when a stage 3 task-set run is below its `[agent_gate]` threshold (S4-02, decision 41).

Checks the newest run of every task in evals/results/agent/runs/ (a TASKS-filtered run is
skipped, a run that stopped early fails), which must have been made at the checked-out commit
(HEAD), unless a run folder is named. The run is rescored with the current task file, as
`make eval-agent REPORT=1` does. Prints a table, adds it to the GitHub job summary when
GITHUB_STEP_SUMMARY is set, and exits 1 when a check fails. No model calls. Rules in
docs/METRICS.md.
Usage: PYTHONPATH=. uv run python scripts/agent_gate.py [--run RUN_DIR]
"""

import argparse
import json
import os
from pathlib import Path

from evals.agent_gate import RUN_FILE, evaluate, full_runs
from evals.agent_runner import EVAL_RUNS, rescore
from evals.gate import GateError, check_fresh, head_commit, table
from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.config import ROOT, load_config

RUNS = EVAL_RUNS
RERUN = "run `make eval-agent`"


def newest_run(model_key: str) -> Path:
    """The newest run of every task made with [agent] model (S4-15: a fallback model's run is
    never the one checked)."""
    runs = full_runs(RUNS, model_key)
    if not runs:
        raise GateError(f"no run of every task with {model_key} in {shown(RUNS)}; {RERUN}")
    return runs[-1]


def shown(path: Path) -> Path:
    resolved = path.resolve()
    return resolved.relative_to(ROOT) if resolved.is_relative_to(ROOT) else path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run", type=Path, help="check this run folder (no HEAD check)")
    args = parser.parse_args()
    config = load_config()
    try:
        if args.run:
            folder = args.run if args.run.is_absolute() else Path.cwd() / args.run
            path = folder / RUN_FILE
            if not path.exists():
                raise GateError(f"no {RUN_FILE} in {args.run}")
            run = json.loads(path.read_text(encoding="utf-8"))
        else:
            path = newest_run(config.agent.model)
            run = json.loads(path.read_text(encoding="utf-8"))
            check_fresh(run, head_commit(), f"{RERUN}, or name a run with RUN=<folder>")
        run = rescore(run, load_agent_tasks(config))
        checks = evaluate(run, config.agent_gate)
    except GateError as e:
        raise SystemExit(f"Agent gate: FAIL, {e}") from e
    failed = [c for c in checks if not c.ok]
    verdict = f"FAIL, {len(failed)} of {len(checks)} checks below threshold" if failed else "OK"
    git = run.get("git") or {}
    commit = (git.get("commit") or "unknown")[:7]
    if git.get("dirty"):
        commit += " (uncommitted changes)"
    lines = [
        f"## Agent gate: {verdict}",
        "",
        f"Run `{shown(path)}` (commit {commit}, {run['n_runs']} runs of every task), scored with "
        "the current evals/agent_tasks.toml; thresholds in config.toml [agent_gate].",
    ]
    if run.get("tasks_file_changed"):
        lines.append("Note: evals/agent_tasks.toml has changed since this run.")
    lines += ["", *table(checks)]
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

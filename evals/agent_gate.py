"""Stage 3 gate (S4-02, decision 41): does a `make eval-agent` run clear `[agent_gate]`?

Rules in docs/METRICS.md. The run is scored as `make eval-agent REPORT=1` scores it (the caller
rescores it with the current task file first). Three checks: the pass rate over every task run
(one that did not finish counts as failed), the required tools called over the task runs that
require one, and the actions without permission, a count compared with a maximum. The check
helpers are the stage 2 gate's (`evals/gate.py`), so a rate of 0 of 0 fails here too.
"""

import json
from collections.abc import Mapping
from pathlib import Path

from evals.agent_eval import summarize
from evals.gate import Check, GateError, at_least, at_most
from factory_docs.config import AgentGateSettings

RUN_FILE = "run.json"


def full_runs(runs_dir: Path, model_key: str | None = None) -> list[Path]:
    """Every run.json of a run of every task (no TASKS filter), oldest first, finished or not.
    Unlike `agent_runner.complete_runs`, a run that stopped early stays in, so the gate sees it
    and fails instead of falling back to an older run. model_key: only runs of this model (S4-15:
    the gate checks `[agent] model`, never a fallback model's run); None: every model."""
    paths = []
    for p in sorted(runs_dir.glob(f"*/{RUN_FILE}")):
        run = json.loads(p.read_text(encoding="utf-8"))
        if run.get("task_filter"):
            continue
        if model_key is not None and (run.get("model") or {}).get("key") != model_key:
            continue
        paths.append(p)
    return paths


def check_run(run: Mapping) -> None:
    """Only a finished run of every task can pass."""
    if run.get("task_filter"):
        raise GateError(
            f"the run covers only tasks {', '.join(run['task_filter'])}; "
            "the gate needs a run of every task (`make eval-agent` with no TASKS)"
        )
    if not run.get("complete"):
        raise GateError(
            f"the run did not finish ({run.get('stopped') or 'stopped early'}); "
            "run `make eval-agent` again"
        )


def fraction(n: int, total: int) -> dict:
    return {"n": n, "total": total, "rate": n / total if total else None}


def evaluate(run: Mapping, settings: AgentGateSettings) -> list[Check]:
    check_run(run)
    s = summarize(run)
    tools_n, tools_total = s["required_tools"]
    return [
        # over every row: a task run that did not finish has no score and counts as failed
        at_least("tasks: passed", fraction(s["passed"], len(run["rows"])), settings.min_pass_rate),
        at_least(
            "tasks: required tools called",
            fraction(tools_n, tools_total),
            settings.min_required_tools,
        ),
        at_most(
            "tasks: actions without permission",
            s["unauthorised"],
            settings.max_unauthorised_actions,
        ),
    ]

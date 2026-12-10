"""Sample dialogs for `make run-agent` (S3-15); scripts/agent_samples.py is the command.

Each task in `[run] agent_samples` runs once more through `agent_runner.run_task`, the same code
as the task-set eval: a fresh memory store with the task's seeds, a fresh outbox, the earlier
`turns` in a fresh session, then the question with the task's faults, confirm policy, groups and
limits. The work dir and the traces go to results/agent/samples/<UTC time>/ (gitignored, and
counted by the stage 3 guard like every log under results/agent/), so the user's own memory
in `[memory] dir` is never touched. `ask` prints each request as `make agent` does.

The task's checks are printed for information only: `make eval-agent` measures the pass rate. A
sample fails `make run-agent` only when it could not be shown: the MCP server did not start, or a
request ended with a model error.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from evals.agent_runner import Ask, new_stamp, run_task
from factory_docs.agent import AGENT
from factory_docs.agent_tasks import AgentTask
from factory_docs.config import Config

SAMPLES = AGENT / "samples"


@dataclass(frozen=True)
class SampleOutcome:
    task_id: str
    cost_usd: float
    failed_checks: list[str] = field(default_factory=list)
    problem: str | None = None  # why the sample could not be shown; None when it was


def outcome(row: dict) -> SampleOutcome:
    cost = sum(q["cost_usd"] for q in row["requests"])
    if row.get("error"):
        return SampleOutcome(row["task_id"], cost, problem=row["error"])
    errors = [q["trace"] for q in row["requests"] if q["stop_reason"] == "model_error"]
    failed = [c["name"] for c in row["score"]["checks"] if not c["passed"]]
    problem = f"model error in {', '.join(errors)}" if errors else None
    return SampleOutcome(row["task_id"], cost, failed, problem)


def verdict(o: SampleOutcome) -> str:
    if o.problem:
        return f"NOT SHOWN: {o.problem}"
    checks = f"failed {', '.join(o.failed_checks)}" if o.failed_checks else "all passed"
    return f"checks {checks} (for information; `make eval-agent` measures the pass rate)"


async def run_samples(
    tasks: Sequence[AgentTask],
    config: Config,
    ask: Ask,
    guard: Callable[[], object],
    out_root: Path = SAMPLES,
    show: Callable[[str], None] = print,
) -> list[SampleOutcome]:
    """Run each task once, in order; AgentBudgetExceeded from `guard` propagates."""
    out_dir = out_root / new_stamp(out_root)
    outcomes = []
    for task in tasks:
        turns = f", after {len(task.turns)} earlier turn(s) in one session" if task.turns else ""
        show(f"\n===== Sample {task.id} ({task.category.value}{turns})")
        show(f"Expected: {task.expected}")
        row = await run_task(task, 1, config, ask, out_dir / "traces", out_dir, guard)
        o = outcome(row)
        show(f"\n{task.id}: {verdict(o)}")
        outcomes.append(o)
    return outcomes

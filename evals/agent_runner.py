"""Run the agent task set N times and score it (S3-14); scripts/eval_agent.py is the command.

Every task run starts clean, in its own work dir results/agent/eval/<run>/<task>-<n>/
(gitignored): a fresh long-term store with the task's seeded memory (`agent_tasks.seed_memory`),
a fresh review-ticket outbox, and for a task with `turns` a fresh session named after the task.
Then:
1. the earlier `turns` are asked live in that session, with the task's groups only (no faults,
   confirm policy no, default limits);
2. the question is asked `repeat` times with the task's faults, confirm policy, groups, limits,
   session and history cap. The request ID is the default one (a hash of the question), so a
   repeat is the same request and finds its ticket;
3. the outbox lines are read and every request's trace is scored (`agent_scorers.score_task`).
Every trace is saved as evals/results/agent/runs/<run>/traces/<task>-<n>[-turn<k>|-rep<k>].json
(committed, counted by the stage 3 guard), and run.json in the same folder holds the rows.
The guard is checked before every request; when it stops the run, run.json says `complete:
false` and why.

`ask` (question, RequestOptions) -> RequestResult is `agent_request.ask_agent` with the client
and retriever bound; a test passes a fake. Async since S4-04: `ask` is awaited and the whole run
is one `asyncio.run` (the async client belongs to one event loop). Tasks still run one after
another.
"""

import hashlib
import json
import subprocess
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from evals.agent_scorers import Request, score_task
from factory_docs.agent import AGENT, EVAL_RUNS, AgentBudgetExceeded, Limits
from factory_docs.agent_request import RequestOptions, RequestResult
from factory_docs.agent_tasks import AGENT_TASKS, AgentTask, seed_memory
from factory_docs.config import ROOT, Config
from factory_docs.extract import prompt_info
from factory_docs.faults import parse_faults
from factory_docs.mcp_client import McpStartError
from factory_docs.memory import LONG_TERM, LongTermStore
from factory_docs.prompts import load_prompt
from factory_docs.review_tickets import AlwaysNo, Outbox, confirm_policy

WORK = AGENT / "eval"  # gitignored work dirs: memory and outbox of each task run
EVAL_DIR = EVAL_RUNS.parent
MD_OUT = EVAL_DIR / "eval.md"
# A run on another model than [agent] model (S4-15: the fallback model's quality, reported, not
# gated) writes here and never into eval.md or the stage 3 report.
OTHER_MODEL_MD = EVAL_DIR / "fallback.md"
RUN_FILE = "run.json"

Ask = Callable[[str, RequestOptions], Awaitable[RequestResult]]


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_state() -> dict:
    def git(*args: str) -> str | None:
        try:
            out = subprocess.run(
                ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
            )
        except (OSError, subprocess.CalledProcessError):
            return None
        return out.stdout.strip()

    status = git("status", "--porcelain")
    return {
        "commit": git("rev-parse", "HEAD"),
        "dirty": bool(status) if status is not None else None,
    }


def new_stamp(runs: Path) -> str:
    stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    name, n = stamp, 1
    while (runs / name).exists():
        n += 1
        name = f"{stamp}_{n}"
    return name


def request_entry(role: str, result: RequestResult) -> dict:
    t = result.run.trace["totals"]
    return {
        "role": role,
        "trace": rel(result.trace_path),
        "stop_reason": result.run.stop_reason,
        "model_calls": t["model_calls"],
        "cost_usd": t["cost_usd"],
    }


def load_requests(row: Mapping, root: Path = ROOT) -> list[Request]:
    return [
        Request(q["role"], json.loads((root / q["trace"]).read_text(encoding="utf-8")))
        for q in row["requests"]
    ]


async def run_task(
    task: AgentTask,
    n: int,
    config: Config,
    ask: Ask,
    traces_dir: Path,
    work_dir: Path,
    guard: Callable[[], object],
) -> dict:
    """One task run (module docstring); returns its row. AgentBudgetExceeded from `guard`
    propagates, with the requests made so far lost from the row (their traces are saved)."""
    name = f"{task.id}-{n}"
    work = work_dir / name
    memory_dir, outbox = work / "memory", work / "outbox.jsonl"
    seed_memory(LongTermStore(memory_dir / LONG_TERM), task.memory, config, task.id)
    session = task.id if task.turns else None
    groups = task.groups or None
    base = Limits.from_config(config)
    row: dict = {"task_id": task.id, "category": task.category.value, "run": n, "requests": []}
    try:
        for k, turn in enumerate(task.turns, start=1):
            guard()
            opts = RequestOptions(
                limits=base,
                confirm=AlwaysNo(),
                groups=groups,
                session=session,
                memory_dir=memory_dir,
                outbox=outbox,
                traces_dir=traces_dir,
                trace_name=f"{name}-turn{k}",
            )
            row["requests"].append(request_entry("turn", await ask(turn, opts)))
        limits = base.with_overrides(**task.limits.given())
        for k in range(1, task.repeat + 1):
            guard()
            opts = RequestOptions(
                limits=limits,
                confirm=confirm_policy(task.confirm),
                faults=parse_faults(task.faults),
                groups=groups,
                session=session,
                history_max_tokens=task.history_max_tokens,
                memory_dir=memory_dir,
                outbox=outbox,
                traces_dir=traces_dir,
                trace_name=name if task.repeat == 1 else f"{name}-rep{k}",
            )
            row["requests"].append(request_entry("question", await ask(task.question, opts)))
    except McpStartError as e:
        row["error"] = f"the MCP server did not start: {e}"
    row["tickets"] = Outbox(outbox).tickets()
    if "error" not in row:
        row["score"] = score_task(task, load_requests(row), row["tickets"]).as_dict()
    return row


def write_run(path: Path, run: Mapping) -> None:
    path.write_text(json.dumps(run, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


async def run_eval(
    config: Config,
    tasks: Sequence[AgentTask],
    ask: Ask,
    n_runs: int,
    guard: Callable[[], object],
    task_filter: Sequence[str] = (),
    runs_dir: Path = EVAL_RUNS,
    work_root: Path = WORK,
    tasks_file: Path = AGENT_TASKS,
    progress: Callable[[str], None] | None = None,
) -> tuple[Path, dict]:
    """Run every task n_runs times (run 1 of every task, then run 2, ...), writing run.json
    after every task run, so a stopped run keeps what it did."""
    if progress is None:  # flushed, so a log file shows each task as it ends

        def progress(line: str) -> None:
            print(line, flush=True)

    stamp = new_stamp(runs_dir)
    run_dir = runs_dir / stamp
    traces_dir = run_dir / "traces"
    traces_dir.mkdir(parents=True)
    path = run_dir / RUN_FILE
    settings = config.agent
    started = time.monotonic()
    run: dict = {
        "kind": "agent_eval_run",
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git": git_state(),
        "tasks_file": {"path": rel(tasks_file), "sha256": sha256(tasks_file)},
        "model": {"key": settings.model, "slug": config.models[settings.model].slug},
        "prompt": prompt_info(load_prompt(settings.prompt, settings.prompt_version)),
        "n_runs": n_runs,
        "task_filter": list(task_filter),
        "complete": False,
        "stopped": None,
        "elapsed_s": 0.0,
        "rows": [],
    }
    try:
        for n in range(1, n_runs + 1):
            for task in tasks:
                progress(f"run {n}/{n_runs} {task.id} ({task.category.value}) ...")
                row = await run_task(task, n, config, ask, traces_dir, work_root / stamp, guard)
                run["rows"].append(row)
                run["elapsed_s"] = round(time.monotonic() - started, 1)
                write_run(path, run)
                score = row.get("score")
                verdict = ("pass" if score["passed"] else "FAIL") if score else row.get("error")
                cost = sum(q["cost_usd"] for q in row["requests"])
                progress(f"  {verdict}, ${cost:.4f}")
        run["complete"] = True
    except AgentBudgetExceeded as e:
        run["stopped"] = f"budget guard: {e}"
    run["elapsed_s"] = round(time.monotonic() - started, 1)
    write_run(path, run)
    return path, run


def rescore(run: dict, tasks: Sequence[AgentTask], tasks_file: Path = AGENT_TASKS) -> dict:
    """Score every row again from its saved traces and tickets with the current task file
    (no model call). A row of a task no longer in the file keeps its saved score."""
    by_id = {t.id: t for t in tasks}
    for row in run["rows"]:
        task = by_id.get(row["task_id"])
        if task is None or row.get("error"):
            continue
        row["score"] = score_task(task, load_requests(row), row["tickets"]).as_dict()
    run["tasks_file_changed"] = sha256(tasks_file) != run["tasks_file"]["sha256"]
    return run


def run_model(run: dict) -> str | None:
    """The model key a run was made with."""
    return (run.get("model") or {}).get("key")


def complete_runs(runs_dir: Path = EVAL_RUNS, model_key: str | None = None) -> list[Path]:
    """Every run that finished and ran every task (no TASKS filter), oldest first (S3-16).
    model_key: only runs of this model (S4-15: the stage 3 report and errors pass `[agent]
    model`, so a fallback model's run stays out); None: every model."""
    paths = []
    for path in sorted(runs_dir.glob(f"*/{RUN_FILE}")):
        run = json.loads(path.read_text(encoding="utf-8"))
        if model_key is not None and run_model(run) != model_key:
            continue
        if run.get("complete") and not run.get("task_filter"):
            paths.append(path)
    return paths


def latest_complete(runs_dir: Path = EVAL_RUNS, model_key: str | None = None) -> Path:
    """The newest run that finished and ran every task (no TASKS filter), of model_key if
    given."""
    paths = complete_runs(runs_dir, model_key)
    if not paths:
        raise SystemExit(f"no complete run of every task in {rel(runs_dir)}; run `make eval-agent`")
    return paths[-1]

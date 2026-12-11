"""Run the agent task set and report its metrics (S3-14).

`make eval-agent`: runs every task of evals/agent_tasks.toml N times (`--runs`, default 3) as
`make agent` would (evals/agent_runner.py: a fresh memory store, outbox and session per task
run; the task's faults, confirm policy, groups and limits), checks each run with
evals/agent_scorers.py, and writes evals/results/agent/runs/<UTC time>/ (run.json and one trace
per request; committed) and evals/results/agent/eval.md (evals/agent_eval.py).
`--tasks A01,A05` runs only those tasks; such a run is saved but never used for eval.md.
`--report` rebuilds eval.md from the newest complete run (or `--run DIR`) with no model call:
every task run is scored again from its saved traces with the task file as it is now. After
eval.md is written, the headline metrics are printed, the cost per 1000 requests among them
(S3-15: the last step of `make run-agent`). Whenever eval.md is written, the generated metrics
section of the stage 3 report, docs/reports/stage-3.md, is rewritten from the same run, with a
table of every complete run (S3-16).

`--model KEY` (S4-15) runs the task set on another model in place of `[agent] model`, e.g. the
fallback model (`make eval-agent RUNS=1 MODEL=gpt-6-luna`). Its run is saved with the others (the
stage 3 guard counts it), but only its own table is written, to evals/results/agent/fallback.md:
eval.md, the stage 3 report, `make agent-gate` and `make agent-errors` use runs of `[agent]
model` only. The quality of the fallback model is reported, not gated.

Paid: the agent model, under the stage 3 guard (`[agent] stop_at_usd`), which counts these
traces and is checked before every request; the MCP server starts for every request.
The loop is async since S4-04: the whole run is one `asyncio.run`, on one async client.
Usage: PYTHONPATH=. uv run python scripts/eval_agent.py [--runs N] [--tasks IDS] [--model KEY]
       [--report [--run DIR]]
"""

import argparse
import asyncio
import json
from pathlib import Path

from evals.agent_eval import (
    REPORT_END,
    REPORT_START,
    headline_table,
    markdown,
    report_section,
    summarize,
)
from evals.agent_runner import (
    MD_OUT,
    OTHER_MODEL_MD,
    RUN_FILE,
    complete_runs,
    latest_complete,
    rel,
    rescore,
    run_eval,
)
from factory_docs.agent import AgentBudgetExceeded, check_agent_budget
from factory_docs.agent_request import ask_agent
from factory_docs.agent_tasks import AgentTask, load_agent_tasks
from factory_docs.clients import make_async_client
from factory_docs.config import ROOT, Config, OpenRouterModel, load_config, load_env
from factory_docs.retrieval_eval import update_section
from factory_docs.retriever import IndexNotReady, open_retriever

REPORT = ROOT / "docs" / "reports" / "stage-3.md"


def print_headline(run: dict) -> None:
    """The metrics table of eval.md, cost per 1000 requests included (S3-15)."""
    print("\n" + "\n".join(headline_table(summarize(run))))


def write_outputs(run: dict, path: Path, tasks: list[AgentTask]) -> None:
    """eval.md and the generated section of the stage 3 report, both from `run` (saved at
    `path`)."""
    MD_OUT.write_text(markdown(run, rel(path)), encoding="utf-8")
    print(f"Wrote {rel(MD_OUT)} from {rel(path)}")
    history = [
        (rel(p), rescore(json.loads(p.read_text(encoding="utf-8")), tasks))
        for p in complete_runs(model_key=run["model"]["key"])
    ]
    update_section(REPORT, report_section(run, rel(path), history), REPORT_START, REPORT_END)
    print(f"Wrote the metrics section of {rel(REPORT)}")


async def run_tasks(
    config: Config, tasks: list[AgentTask], runs: int, guard, wanted: list[str]
) -> tuple[Path, dict]:
    """The task runs on one async client and one retriever (S4-04)."""
    async with make_async_client(config.agent.model, config) as client:
        with open_retriever(config) as retriever:

            async def ask(question, opts):
                return await ask_agent(question, config, client, retriever, opts)

            return await run_eval(config, tasks, ask, runs, guard, task_filter=wanted)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=3, help="runs of every task (default 3)")
    parser.add_argument("--tasks", help="only these task IDs, e.g. A01,A05")
    parser.add_argument("--report", action="store_true", help="rebuild eval.md, no model call")
    parser.add_argument("--run", type=Path, help="with --report: this run dir, not the newest")
    parser.add_argument("--model", help="model key in config.toml instead of [agent] model")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    config = load_config()
    primary = config.agent.model
    if args.model and args.model != primary:
        if args.report:
            parser.error("--model runs the task set; --report rebuilds eval.md for [agent] model")
        if not isinstance(config.models.get(args.model), OpenRouterModel):
            parser.error(f"--model {args.model!r}: not an OpenRouter model in config.toml")
        config = config.model_copy(
            update={"agent": config.agent.model_copy(update={"model": args.model})}
        )
    tasks = load_agent_tasks(config)

    if args.report:
        path = (args.run / RUN_FILE) if args.run else latest_complete(model_key=primary)
        if not path.exists():
            raise SystemExit(f"no {RUN_FILE} in {args.run}")
        run = rescore(json.loads(path.read_text(encoding="utf-8")), tasks)
        write_outputs(run, path, tasks)
        print_headline(run)
        return

    wanted = [t.strip() for t in args.tasks.split(",") if t.strip()] if args.tasks else []
    unknown = sorted(set(wanted) - {t.id for t in tasks})
    if unknown:
        parser.error(f"--tasks: unknown {', '.join(unknown)}")
    if wanted:
        tasks = [t for t in tasks if t.id in wanted]
    load_env()

    def guard() -> float:
        return check_agent_budget(config)

    try:
        spent = guard()
    except AgentBudgetExceeded as e:
        raise SystemExit(f"Budget guard: {e}") from e
    requests = sum(len(t.turns) + t.repeat for t in tasks) * args.runs
    print(
        f"{len(tasks)} tasks x {args.runs} runs = {requests} agent requests; stage 3 so far "
        f"${spent:.4f} of ${config.agent.stop_at_usd:.2f}"
    )
    try:
        path, run = asyncio.run(run_tasks(config, tasks, args.runs, guard, wanted))
    except IndexNotReady as e:
        raise SystemExit(str(e)) from e
    print(f"Wrote {rel(path)}")
    if config.agent.model != primary:  # S4-15: another model's table only, never eval.md
        OTHER_MODEL_MD.write_text(markdown(run, rel(path)), encoding="utf-8")
        print(f"Wrote {rel(OTHER_MODEL_MD)} ({config.agent.model}; not gated)")
        print_headline(run)
    elif run["complete"] and not wanted:
        write_outputs(run, path, tasks)
        print_headline(run)
    else:
        print(markdown(run, rel(path)))
    if not run["complete"]:
        raise SystemExit(f"Stopped: {run['stopped']}")


if __name__ == "__main__":
    main()

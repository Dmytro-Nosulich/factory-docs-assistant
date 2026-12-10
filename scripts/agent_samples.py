"""Run the `[run] agent_samples` tasks as sample dialogs and print them like `make agent` (S3-15).

Each task runs once in a fresh memory store and outbox (evals/agent_samples.py), starting our MCP
server for every request as `make agent` does. Traces go to results/agent/samples/<UTC time>/
(gitignored). Exits 1 when a sample could not be shown (the MCP server did not start, or a model
error); a failed task check is printed, not an error.

Paid: the agent model, under the stage 3 guard (`[agent] stop_at_usd`), checked before every
request. The loop is async since S4-04; all samples run in one `asyncio.run`.
Usage: PYTHONPATH=. uv run python scripts/agent_samples.py
"""

import asyncio
from collections.abc import Callable

from evals.agent_samples import SampleOutcome, run_samples
from factory_docs.agent import AgentBudgetExceeded, check_agent_budget
from factory_docs.agent_display import print_request
from factory_docs.agent_request import ask_agent
from factory_docs.agent_tasks import AgentTask, load_agent_tasks
from factory_docs.clients import make_async_client
from factory_docs.config import Config, load_config, load_env
from factory_docs.pipeline import sample_tasks
from factory_docs.retriever import IndexNotReady, open_retriever


async def run_all(
    tasks: list[AgentTask],
    config: Config,
    guard: Callable[[], float],
    spent: dict[str, float],
) -> list[SampleOutcome]:
    """Every sample on one async client and one retriever (S4-04)."""
    stop_at = config.agent.stop_at_usd
    async with make_async_client(config.agent.model, config) as client:
        with open_retriever(config) as retriever:

            async def ask(question, opts):
                result = await ask_agent(question, config, client, retriever, opts)
                print_request(question, result, opts.faults, spent["before"], stop_at)
                return result

            return await run_samples(tasks, config, ask, guard)


def main() -> None:
    config = load_config()
    try:
        tasks = sample_tasks(config.run.agent_samples, load_agent_tasks(config))
    except ValueError as e:
        raise SystemExit(str(e)) from e
    load_env()
    stop_at = config.agent.stop_at_usd
    spent = {"before": 0.0}  # the guard total before the next request, for its last line

    def guard() -> float:
        spent["before"] = check_agent_budget(config)
        return spent["before"]

    try:
        start = guard()
    except AgentBudgetExceeded as e:
        raise SystemExit(f"Budget guard: {e}") from e

    try:
        outcomes = asyncio.run(run_all(tasks, config, guard, spent))
    except IndexNotReady as e:
        raise SystemExit(str(e)) from e
    except AgentBudgetExceeded as e:
        raise SystemExit(f"Budget guard: {e}") from e

    cost = sum(o.cost_usd for o in outcomes)
    print(
        f"\n{len(outcomes)} sample dialogs ({', '.join(o.task_id for o in outcomes)}): "
        f"${cost:.4f}; stage 3 so far ${start + cost:.4f} of ${stop_at:.2f}"
    )
    not_shown = [o.task_id for o in outcomes if o.problem]
    if not_shown:
        raise SystemExit(f"No answer could be shown for: {', '.join(not_shown)}")


if __name__ == "__main__":
    main()

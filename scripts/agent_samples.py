"""Run the `[run] agent_samples` tasks as sample dialogs and print them like `make agent` (S3-15).

Each task runs once in a fresh memory store and outbox (evals/agent_samples.py), starting our MCP
server for every request as `make agent` does. Traces go to results/agent/samples/<UTC time>/
(gitignored). Exits 1 when a sample could not be shown (the MCP server did not start, or a model
error); a failed task check is printed, not an error.

Paid: the agent model, under the stage 3 guard (`[agent] stop_at_usd`), checked before every
request.
Usage: PYTHONPATH=. uv run python scripts/agent_samples.py
"""

from evals.agent_samples import run_samples
from factory_docs.agent import AgentBudgetExceeded, check_agent_budget
from factory_docs.agent_display import print_request
from factory_docs.agent_request import ask_agent
from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.clients import make_client
from factory_docs.config import load_config, load_env
from factory_docs.pipeline import sample_tasks
from factory_docs.retriever import IndexNotReady, open_retriever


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

    client = make_client(config.agent.model, config)
    try:
        with open_retriever(config) as retriever:

            def ask(question, opts):
                result = ask_agent(question, config, client, retriever, opts)
                print_request(question, result, opts.faults, spent["before"], stop_at)
                return result

            outcomes = run_samples(tasks, config, ask, guard)
    except IndexNotReady as e:
        raise SystemExit(str(e)) from e
    except AgentBudgetExceeded as e:
        raise SystemExit(f"Budget guard: {e}") from e
    finally:
        client.close()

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

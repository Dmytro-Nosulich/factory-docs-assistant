"""Helpers for the one-command runs: `make run-rag` (stage 2, S2-15) and `make run-agent` (stage 3,
S3-15).

Both chain make targets (see the Makefile). `make run-rag`: preflight, parse, clean, chunk,
index (only when stale), the gold and dev-set checks, the evals, sample answers and the cost
report. `make run-agent`: preflight, the same corpus and index steps, the registry, the
task-set check, the task-set eval, sample dialogs and the cost per 1000 requests. This module
holds the parts with logic in them, so they are unit-tested: what preflight checks, and which
development questions and tasks are the samples.
"""

from collections.abc import Mapping, Sequence

from factory_docs.agent_tasks import AgentTask
from factory_docs.config import Config
from factory_docs.dev_questions import DevQuestion

KEY = "OPENROUTER_API_KEY"


def key_problems(env: Mapping[str, str]) -> list[str]:
    """The OpenRouter key check both runs share; env is the environment after `.env` is read."""
    if not env.get(KEY, "").strip():
        return [f"{KEY} is not set: copy .env.example to .env and fill it in"]
    return []


def preflight_problems(config: Config, env: Mapping[str, str], spent_usd: float) -> list[str]:
    """What stops `make run-rag` before any slow step; empty when it can go ahead.

    env: the environment after `.env` is read. spent_usd: the stage 2 answer logs so far
    (`answer.spent_on_answers`), against the guard `[answer] stop_at_usd` (decision 18).
    """
    problems = key_problems(env)
    limit = config.answer.stop_at_usd
    if spent_usd >= limit:
        problems.append(
            f"stage 2 answers have cost ${spent_usd:.4f}, at or above [answer] stop_at_usd "
            f"${limit:.2f} (decision 18); raise it in config.toml or clear results/answers/ "
            "and results/judgements/"
        )
    return problems


def sample_questions(ids: Sequence[str], questions: Sequence[DevQuestion]) -> list[DevQuestion]:
    """The `[run] sample_questions`, in their configured order; unknown IDs are an error."""
    by_id = {q.id: q for q in questions}
    unknown = [i for i in ids if i not in by_id]
    if unknown:
        raise ValueError(f"[run] sample_questions not in evals/dev_questions.toml: {unknown}")
    return [by_id[i] for i in ids]


def agent_preflight_problems(config: Config, env: Mapping[str, str], spent_usd: float) -> list[str]:
    """What stops `make run-agent` (stage 3) before any slow step; empty when it can go ahead.

    spent_usd: the stage 3 logs so far (`agent.spent_on_agent`), against the guard `[agent]
    stop_at_usd` (decision 29). The guard is checked again before every agent request, so a run
    that reaches it on the way stops there and `make run-agent` fails.
    """
    problems = key_problems(env)
    limit = config.agent.stop_at_usd
    if spent_usd >= limit:
        problems.append(
            f"stage 3 agent logs have cost ${spent_usd:.4f}, at or above [agent] stop_at_usd "
            f"${limit:.2f} (decision 29); raise it in config.toml"
        )
    return problems


def sample_tasks(ids: Sequence[str], tasks: Sequence[AgentTask]) -> list[AgentTask]:
    """The `[run] agent_samples`, in their configured order; unknown IDs are an error."""
    by_id = {t.id: t for t in tasks}
    unknown = [i for i in ids if i not in by_id]
    if unknown:
        raise ValueError(f"[run] agent_samples not in evals/agent_tasks.toml: {unknown}")
    return [by_id[i] for i in ids]

"""Check that a one-command run can finish before it starts the slow steps (S2-15; S3-15).

Reads .env, then fails in about a second when the OpenRouter key is missing or the stage's budget
guard is already reached, instead of after ten minutes of parsing and indexing.
- `--stage 2` (default, `make run-rag`): the stage 2 guard `[answer] stop_at_usd`.
- `--stage 3` (`make run-agent`): the stage 3 guard `[agent] stop_at_usd`.
Rules in `factory_docs.pipeline`.
Usage: uv run python scripts/preflight.py [--stage 2|3]
"""

import argparse
import os
import platform

from factory_docs.agent import spent_on_agent
from factory_docs.answer import spent_on_answers
from factory_docs.config import load_config, load_env
from factory_docs.pipeline import agent_preflight_problems, preflight_problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stage", type=int, choices=[2, 3], default=2)
    args = parser.parse_args()
    config = load_config()
    load_env()
    if args.stage == 3:
        command, what = "make run-agent", "stage 3 agent logs"
        spent, limit = spent_on_agent(), config.agent.stop_at_usd
        problems = agent_preflight_problems(config, os.environ, spent)
    else:
        command, what = "make run-rag", "stage 2 answers"
        spent, limit = spent_on_answers(), config.answer.stop_at_usd
        problems = preflight_problems(config, os.environ, spent)
    if problems:
        raise SystemExit(f"{command} cannot start:\n" + "\n".join(f"  - {p}" for p in problems))
    print(
        f"Preflight OK: Python {platform.python_version()} on {platform.platform()}; key set; "
        f"{what} so far ${spent:.4f} of ${limit:.2f}"
    )


if __name__ == "__main__":
    main()

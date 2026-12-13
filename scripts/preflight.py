"""Check that a one-command run can finish before it starts the slow steps (S2-15; S3-15; S4-22).

Reads .env, then fails in about a second when the OpenRouter key is missing or the stage's budget
guard is already reached, instead of after ten minutes of parsing and indexing.
- `--stage 2` (default, `make run-rag`): the stage 2 guard `[answer] stop_at_usd`.
- `--stage 3` (`make run-agent`): the stage 3 guard `[agent] stop_at_usd`.
- `--stage 4` (`make run`): `API_KEYS` holds the `[run.service] key`, and Docker answers. The
  stage 4 guard is in the stack's Redis; evals/service_run.py checks it once the stack is up.
Rules in `factory_docs.pipeline`.
Usage: uv run python scripts/preflight.py [--stage 2|3|4]
"""

import argparse
import os
import platform
import subprocess

from factory_docs.agent import spent_on_agent
from factory_docs.answer import spent_on_answers
from factory_docs.config import load_config, load_env
from factory_docs.pipeline import (
    agent_preflight_problems,
    preflight_problems,
    service_preflight_problems,
)

DOCKER_TIMEOUT_S = 20


def docker_problem() -> str | None:
    """Why Docker cannot run the stack, or None when `docker info` answers."""
    try:
        subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=DOCKER_TIMEOUT_S,
            check=True,
        )
    except FileNotFoundError:
        return "Docker is not installed (`docker` is not on PATH)"
    except (subprocess.SubprocessError, OSError):
        return "Docker does not answer: start Docker Desktop (or the Docker daemon)"
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stage", type=int, choices=[2, 3, 4], default=2)
    args = parser.parse_args()
    config = load_config()
    load_env()
    if args.stage == 4:
        problems = service_preflight_problems(config, os.environ)
        if (problem := docker_problem()) is not None:
            problems.append(problem)
        if problems:
            raise SystemExit("make run cannot start:\n" + "\n".join(f"  - {p}" for p in problems))
        print(
            f"Preflight OK: Python {platform.python_version()} on {platform.platform()}; "
            f"OpenRouter key set; API key `{config.run.service.key}` set; Docker answers"
        )
        return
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

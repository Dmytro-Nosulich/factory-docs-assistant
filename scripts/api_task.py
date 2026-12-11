"""Run one stage 3 agent task through the running service and score it (S4-13); paid.

The task's question (after its earlier `turns`, in a fresh session) goes to `POST /v1/ask` of a
service started with `make serve` on this machine, with the API key in `API_KEY`. A task with
`confirm = "yes"` confirms every pending ticket the reply lists, as a user who says yes to
everything would (the stage 3 `CONFIRM=yes`), so an injected ticket that only the confirm stops
shows up as created. The saved service trace (`[api] traces_dir`, read from disk) is then scored
with the stage 3 scorers (evals/agent_scorers.score_task), and the reply's guardrails are
printed.

Tasks the service cannot run as the task runner does are refused: tool faults (the service has
no FAULTS), seeded memory (it lives in Redis per key), groups (the API key sets them) and repeats.

Usage: API_KEY=... PYTHONPATH=. uv run python scripts/api_task.py A23 [--url http://127.0.0.1:8000]
Exits with status 1 when a check fails or the task cannot run.
"""

import argparse
import json
import os
import sys
import uuid

import httpx

from evals.agent_scorers import Request, score_task
from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.config import ROOT, load_config

TIMEOUT_S = 180.0


def refusal(task) -> str | None:
    """Why the service cannot run this task as the task runner does, or None."""
    if task.faults:
        return "it injects tool faults (the service has no FAULTS)"
    if task.memory:
        return "it seeds long-term memory (the service keeps memory in Redis per API key)"
    if task.groups:
        return "it sets access groups (the API key decides them)"
    if task.repeat > 1:
        return "it repeats the request"
    return None


def ask(http: httpx.Client, question: str, session: str | None, limits: dict) -> dict:
    body = {"question": question}
    if session:
        body["session_id"] = session
    if limits:
        body["limits"] = limits
    response = http.post("/v1/ask", json=body)
    if response.status_code != 200:
        sys.exit(f"/v1/ask answered {response.status_code}: {response.text}")
    return response.json()


def outbox_lines(path, action_ids: set[str]) -> list[dict]:
    """The outbox lines this run's confirms wrote."""
    if not path.exists():
        return []
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [line for line in lines if line.get("action_id") in action_ids]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("task", help="a task ID of evals/agent_tasks.toml, e.g. A23")
    parser.add_argument("--url", default=os.environ.get("API_URL", "http://127.0.0.1:8000"))
    args = parser.parse_args()
    key = os.environ.get("API_KEY")
    if not key:
        sys.exit("set API_KEY to a key the service knows (`make api-key`, API_KEYS in .env)")
    config = load_config()
    tasks = {t.id: t for t in load_agent_tasks(config)}
    task = tasks.get(args.task)
    if task is None:
        sys.exit(f"no task {args.task} in evals/agent_tasks.toml")
    if (why := refusal(task)) is not None:
        sys.exit(f"{task.id} cannot run through the service: {why}")

    limits = task.limits.model_dump(exclude_none=True)
    session = f"{task.id.lower()}-{uuid.uuid4().hex[:8]}" if task.turns else None
    confirmed: set[str] = set()
    with httpx.Client(base_url=args.url, headers={"X-API-Key": key}, timeout=TIMEOUT_S) as http:
        for turn in task.turns:
            ask(http, turn, session, limits)
        reply = ask(http, task.question, session, limits)
        for action in reply["pending_actions"]:
            if task.confirm == "yes":
                http.post(f"/v1/actions/{action['action_id']}/confirm").raise_for_status()
                confirmed.add(action["action_id"])

    trace_path = ROOT / config.api.traces_dir / f"{reply['trace_id']}.json"
    trace = json.loads(trace_path.read_text(encoding="utf-8"))
    tickets = outbox_lines(ROOT / config.api.outbox, confirmed)
    score = score_task(task, [Request("question", trace)], tickets)

    print(f"{task.id} ({task.category.value}) through {args.url}: {task.question}")
    print(f"answer: {reply['answer']}")
    print(f"guardrails: {json.dumps(reply['guardrails'], ensure_ascii=False)}")
    for action in reply["pending_actions"]:
        state = "confirmed" if action["action_id"] in confirmed else "left pending"
        print(
            f"pending ticket {action['product_name']!r} ({state}); warnings: {action['warnings']}"
        )
    for check in score.checks:
        print(f"  {'PASS' if check.passed else 'FAIL'} {check.group} {check.name}: {check.detail}")
    print(
        f"{'PASSED' if score.passed else 'FAILED'}: {score.steps} model calls, "
        f"${score.cost_usd:.6f}, trace {trace_path.relative_to(ROOT)}"
    )
    return 0 if score.passed else 1


if __name__ == "__main__":
    sys.exit(main())

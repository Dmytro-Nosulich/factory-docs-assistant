"""Ask the agent one question: tools, limits and a trace (S3-04).

Usage: uv run python scripts/agent.py "question" [--max-steps N] [--max-tokens N]
       [--max-usd X] [--timeout S] [--faults timeout,lost,closed,429,503,schema]
       [--confirm ask|yes|no] [--request-id ID] [--groups public,ehs]
       [--session NAME] [--history-max-tokens N] [--memory-dir PATH]
The agent (`[agent]` in config.toml) answers with the corpus tools (S3-03),
create_review_ticket (S3-06) and the SDS registry tools of our MCP server (S3-08) within the
request limits; the options lower or raise a limit for this request only. Prints the answer,
each search and the citation check (S3-09), the stop reason, the steps, tokens and cost, and
writes the trace to
results/agent/traces/<UTC time>.json (gitignored). Refuses to start when results/agent/ already
costs `[agent] stop_at_usd` (the stage 3 guard, decision 29). --faults injects tool faults
(S3-05, factory_docs.faults) and records them in the trace. --confirm is the policy for a new
review ticket: ask (the default) shows the ticket and waits for y/N, yes and no answer without
asking. --request-id sets the
request part of the idempotency key (default: a hash of the question, so the same question sent
again finds its ticket). --groups sets the caller's access groups (default `[registry]
caller_groups`): the MCP server is started with them, and the corpus tools leave out the
restricted documents of the other groups. The server runs as a subprocess for this request; its
log lines (stderr) start with "sds-registry:". Memory (S3-11, factory_docs.memory): the
long-term facts in `[memory] dir` (or --memory-dir) are shown to the model, and remember_fact
may add one. --session continues a dialog: its earlier turns are sent, the oldest folded into a
summary first when they are over `[memory] history_max_tokens` (or --history-max-tokens; one
more paid call), and this turn is saved after the answer. Corrections from `make feedback`
(S3-12) are shown too, the newest `[memory] max_corrections_shown`. Paid: one model call per
step. The loop is async since S4-04 and runs here through `asyncio.run`.
"""

import argparse
import asyncio
from pathlib import Path

from factory_docs.agent import AgentBudgetExceeded, Limits, check_agent_budget
from factory_docs.agent_display import print_request
from factory_docs.agent_request import RequestOptions, RequestResult, ask_agent
from factory_docs.clients import make_async_client
from factory_docs.config import Config, load_config, load_env
from factory_docs.faults import parse_faults
from factory_docs.mcp_client import McpStartError
from factory_docs.memory import memory_dir_for, session_path
from factory_docs.registry_server import parse_groups
from factory_docs.retriever import IndexNotReady, open_retriever
from factory_docs.review_tickets import POLICIES, confirm_policy


async def answer(question: str, config: Config, opts: RequestOptions) -> RequestResult:
    """One request on the async client and the shared retriever (S4-04)."""
    async with make_async_client(config.agent.model, config) as client:
        with open_retriever(config) as retriever:
            return await ask_agent(question, config, client, retriever, opts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("question")
    parser.add_argument("--max-steps", type=int, help="model calls, the wrap-up included")
    parser.add_argument("--max-tokens", type=int, help="prompt + completion tokens, all calls")
    parser.add_argument("--max-usd", type=float, help="reported cost of all calls")
    parser.add_argument("--timeout", type=float, help="seconds for the whole request")
    parser.add_argument("--faults", help="tool faults to inject, e.g. 503 or 503:1,schema")
    parser.add_argument("--confirm", choices=list(POLICIES), default="ask", help="ticket policy")
    parser.add_argument("--request-id", help="request part of the idempotency key")
    parser.add_argument("--groups", help="the caller's access groups, e.g. public,ehs")
    parser.add_argument("--session", help="continue (or start) this dialog, e.g. demo")
    parser.add_argument("--history-max-tokens", type=int, help="the history cap, this request")
    parser.add_argument("--memory-dir", type=Path, help="default: [memory] dir")
    args = parser.parse_args()
    if not args.question.strip():
        raise SystemExit('Give a question: make agent Q="..."')
    try:
        faults = parse_faults(args.faults)
    except ValueError as e:
        parser.error(str(e))

    config = load_config()
    settings = config.agent
    groups = parse_groups(args.groups) if args.groups else list(config.registry.caller_groups)
    unknown = sorted(set(groups) - config.registry.groups())
    if not groups or unknown:
        parser.error(f"--groups: unknown {unknown}; known: {sorted(config.registry.groups())}")
    limits = Limits.from_config(config).with_overrides(
        max_steps=args.max_steps,
        max_tokens=args.max_tokens,
        max_usd=args.max_usd,
        request_timeout_s=args.timeout,
    )
    if limits.max_steps < 2:
        parser.error("--max-steps must be at least 2 (one tool step and the wrap-up call)")
    load_env()
    try:
        spent = check_agent_budget(config)
    except AgentBudgetExceeded as e:
        raise SystemExit(f"Budget guard: {e}") from e

    memory_dir = memory_dir_for(config, args.memory_dir)
    if args.session:
        try:
            session_path(memory_dir, args.session)
        except ValueError as e:
            parser.error(f"--session: {e}")
    opts = RequestOptions(
        limits=limits,
        confirm=confirm_policy(args.confirm),
        faults=faults,
        request_id=args.request_id,
        groups=groups,
        session=args.session,
        history_max_tokens=args.history_max_tokens,
        memory_dir=memory_dir,
    )
    try:
        result = asyncio.run(answer(args.question, config, opts))
    except (IndexNotReady, McpStartError) as e:
        raise SystemExit(str(e)) from e
    print_request(args.question, result, faults, spent, settings.stop_at_usd)


if __name__ == "__main__":
    main()

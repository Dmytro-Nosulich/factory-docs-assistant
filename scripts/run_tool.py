"""Run one agent tool through the registry on the real index, with no model call (S3-03).

Usage: uv run python scripts/run_tool.py --name search_corpus --args '{"query": "..."}' [--pretty]
       [--faults timeout,lost,429,503,schema] [--confirm no|yes|ask] [--request-id ID]
       [--outbox PATH] [--user-message TEXT] [--memory-dir PATH]
       uv run python scripts/run_tool.py --specs
Prints the status, the duration and the text the model would get back, so a tool, its argument
checks and its error texts can be tried by hand. --specs prints the tool definitions that
`chat_with_tools` sends. --faults injects tool faults (S3-05) and prints every attempt, with
the real backoff waits. create_review_ticket (S3-06) writes to `[tools] outbox` or --outbox,
with the --confirm policy (default no: nothing is written unless you ask for it) and the
request ID `manual` unless --request-id is given. remember_fact (S3-11) checks its value against
--user-message (default empty, so every value is rejected) and writes to the long-term store in
`[memory] dir` or --memory-dir. Free: the index and models are local.
"""

import argparse
import asyncio
import json
from pathlib import Path

from factory_docs.config import load_config
from factory_docs.corpus_tools import agent_registry
from factory_docs.faults import parse_faults
from factory_docs.memory import LONG_TERM, LongTermStore, memory_dir_for, writer_for
from factory_docs.models import ToolCall
from factory_docs.retriever import open_retriever
from factory_docs.review_tickets import POLICIES, confirm_policy, review_tickets_for


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--specs", action="store_true", help="print the tool definitions")
    parser.add_argument("--name", help="tool name, e.g. search_corpus")
    parser.add_argument("--args", default="{}", help="the arguments as the model writes them")
    parser.add_argument("--pretty", action="store_true", help="indent the JSON reply")
    parser.add_argument("--faults", help="tool faults to inject, e.g. 503 or 503:1,schema")
    parser.add_argument("--confirm", choices=list(POLICIES), default="no", help="ticket policy")
    parser.add_argument("--request-id", default="manual", help="for the idempotency key")
    parser.add_argument("--outbox", type=Path, help="ticket outbox (default: [tools] outbox)")
    parser.add_argument("--user-message", default="", help="what remember_fact checks against")
    parser.add_argument("--memory-dir", type=Path, help="default: [memory] dir")
    args = parser.parse_args()
    if not args.specs and not args.name:
        parser.error("give --name and --args, or --specs")
    try:
        faults = parse_faults(args.faults)
    except ValueError as e:
        parser.error(str(e))

    config = load_config()
    tickets = review_tickets_for(
        config, confirm_policy(args.confirm), "", args.request_id, args.outbox
    )
    store = LongTermStore(memory_dir_for(config, args.memory_dir) / LONG_TERM)
    writer = writer_for(config, store, args.user_message, args.request_id)
    with (
        open_retriever(config) as retriever,
        agent_registry(config, retriever, tickets, faults, memory=writer) as registry,
    ):
        if args.specs:
            print(json.dumps(registry.specs(), indent=2, ensure_ascii=False))
            print(f"description versions: {registry.versions()}")
            return
        call = ToolCall(id="manual-1", name=args.name, arguments=args.args)
        result = asyncio.run(registry.run(call))  # the registry is async since S4-04
    if faults:
        print(f"injected faults: {', '.join(f.describe() for f in faults)}")
    for n, attempt in enumerate(result.attempts, 1):
        wait = f", then waited {attempt['wait_s']:g} s" if "wait_s" in attempt else ""
        print(f"attempt {n}: {attempt['error'] or 'ok'}{wait}")
    print(f"status {result.status}, {result.duration_s} s, {len(result.content)} characters")
    for action in tickets.actions:
        print(f"review ticket: {action}")
    for write in writer.writes:
        print(f"memory: {write}")
    if result.detail and result.status == "bad_response":
        print(f"detail (trace only):\n{result.detail}")
    content = result.content
    if args.pretty:
        content = json.dumps(json.loads(content), indent=2, ensure_ascii=False)
    print(content)


if __name__ == "__main__":
    main()

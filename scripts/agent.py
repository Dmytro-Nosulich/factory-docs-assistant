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
step.
"""

import argparse
from pathlib import Path

from factory_docs.agent import (
    AgentBudgetExceeded,
    Limits,
    Prices,
    check_agent_budget,
    run_agent,
    save_trace,
    trace_header,
)
from factory_docs.clients import make_client
from factory_docs.config import ROOT, load_config, load_env
from factory_docs.corpus_tools import agent_registry
from factory_docs.faults import parse_faults
from factory_docs.mcp_client import McpConnection, McpStartError, mcp_agent_tools, server_parameters
from factory_docs.memory import (
    LONG_TERM,
    LongTermStore,
    add_turn,
    compact,
    load_session,
    memory_context,
    memory_dir_for,
    writer_for,
)
from factory_docs.prompts import load_prompt
from factory_docs.registry_server import parse_groups
from factory_docs.retriever import IndexNotReady, open_retriever
from factory_docs.review_tickets import POLICIES, confirm_policy, review_tickets_for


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

    prompt = load_prompt(settings.prompt, settings.prompt_version)
    prices = Prices.of(config.models[settings.model])
    client = make_client(settings.model, config)
    tickets = review_tickets_for(
        config, confirm_policy(args.confirm), args.question, args.request_id
    )
    header = trace_header(config, settings.model, [f.describe() for f in faults])
    memory_dir = memory_dir_for(config, args.memory_dir)
    store = LongTermStore(memory_dir / LONG_TERM)
    try:
        session = load_session(memory_dir, args.session) if args.session else None
    except ValueError as e:
        parser.error(f"--session: {e}")
    compaction = None
    if session is not None:
        cap = args.history_max_tokens or config.memory.history_max_tokens
        summary_prompt = load_prompt(
            config.memory.summary_prompt, config.memory.summary_prompt_version
        )
        compaction = compact(
            session, client, summary_prompt, prices, cap, config.memory.summary_max_words
        )
    writer = writer_for(config, store, args.question, tickets.request_id, session)
    memory = memory_context(
        memory_dir, store, writer, session, compaction, config.memory.max_corrections_shown
    )
    connection = McpConnection(server_parameters(groups), config.tools.timeout_s)
    try:
        with (
            connection,
            open_retriever(config) as retriever,
            agent_registry(
                config,
                retriever,
                tickets,
                faults,
                mcp_tools=mcp_agent_tools(connection, settings.mcp_tools),
                caller_groups=groups,
                memory=writer,
            ) as registry,
        ):
            listed = [t.name for t in connection.tools]
            run = run_agent(
                args.question,
                client,
                registry,
                prompt,
                limits,
                prices,
                header=header | tickets.header() | {"caller_groups": groups},
                actions=tickets.actions,
                memory=memory,
            )
            used = [
                r["name"]
                for step in run.trace["steps"]
                for r in step.get("tool_results", [])
                if r["name"] in settings.mcp_tools
            ]
            run.trace["mcp"] = connection.info(list(dict.fromkeys(used))) | {
                "tools_allowed": settings.mcp_tools,
                "tools_ignored": [n for n in listed if n not in settings.mcp_tools],
            }
    except (IndexNotReady, McpStartError) as e:
        raise SystemExit(str(e)) from e
    finally:
        client.close()
    path = save_trace(run.trace)
    if session is not None:
        add_turn(session, args.question, run, str(path.relative_to(ROOT)), memory.carried)
        session.save()

    mcp = run.trace["mcp"]
    print(
        f"\nMCP server {mcp['server']} {mcp['version']} started in {mcp['start_s']} s with groups "
        f"{', '.join(groups)}; tools {', '.join(mcp['tools_allowed'])}"
        + (f" (ignored: {', '.join(mcp['tools_ignored'])})" if mcp["tools_ignored"] else "")
    )
    if faults:
        print(f"Injected faults: {', '.join(f.describe() for f in faults)}")
    print(f"Question: {args.question}\n")
    print(run.answer)
    print()
    for step in run.trace["steps"]:
        call = step.get("call")
        tools = ", ".join(
            f"{r['name']}({r['arguments']}) -> {r['status']} {r['duration_s']} s"
            + (f", {len(r['attempts'])} attempts" if len(r["attempts"]) > 1 else "")
            for r in step.get("tool_results", [])
        )
        if call:
            tokens = f"{call['prompt_tokens']}/{call['completion_tokens']} tokens"
            usage = f"{tokens}, ${call['cost_usd_counted']:.6f}"
            print(f"step {step['step']} {step['kind']}: {usage}" + (f"; {tools}" if tools else ""))
        else:
            print(f"step {step['step']} {step['kind']}: {step.get('error') or step.get('skipped')}")
    for action in tickets.actions:
        what = action.get("ticket_id") or ", ".join(action.get("fields", []))
        print(f"review ticket: {action['action']} {what}")
    for search in run.trace["searches"]:
        weak = " weak_match" if search.get("weak_match") else ""
        best = f", best {search['best_score']:.2f}" if search.get("best_score") is not None else ""
        where = f"search (step {search['step']}): {search['arguments']}"
        print(f"{where} -> {search['status']}{best}{weak}")
    citations = run.trace["citations"]
    checked = citations["final"] or citations["first"]
    counted = (
        f" ({len(checked['chunks'])} chunks, {len(checked['records'])} records)" if checked else ""
    )
    print(f"Citations: {citations['status']}{counted}")
    m = run.trace["memory"]
    facts = ", ".join(f"{f['key']}={f['value']}" for f in m["long_term"]["facts_shown"])
    print(f"Memory: long-term facts shown: {facts or 'none'}")
    for c in m["long_term"]["corrections_shown"]:
        about = (c.get("about") or {}).get("question", "?")
        print(f"memory: correction shown, about {about!r}: {c['value'] or '(rated wrong)'}")
    for e in m["long_term"]["expired_dropped"]:
        print(f"memory: expired and dropped {e['key']}={e['value']} (expired {e['expires_at']})")
    for w in m["writes"]:
        extra = f", was {w['previous_value']}" if w.get("previous_value") else ""
        missing = w.get("missing_words")
        missing = f", missing words: {', '.join(missing)}" if missing else ""
        print(f"memory: {w['action']} {w['key']}={w['value']}{extra}{missing}")
    if m["session"]:
        sess, summary = m["session"], m["summary"]
        print(
            f"Session {sess['name']} turn {sess['turn']}: earlier turns sent "
            f"{sess['kept_turns'] or 'none'} (~{sess['history_tokens']} tokens), summary "
            f"{'shown' if sess['summary_shown'] else 'none'}; cap check {summary['status']}"
            + (f", folded turns {summary['folded_turns']}" if summary.get("folded_turns") else "")
            + (f": {summary['error']}" if summary.get("error") else "")
        )
    t = run.trace["totals"]
    print(
        f"\nStop reason: {run.stop_reason}{' (partial)' if run.partial else ''}; "
        f"{t['model_calls']} model calls, {t['tool_calls']} tool calls, {t['tokens']} tokens, "
        f"${t['cost_usd']:.6f}"
        + (f" (memory summary ${t['memory_cost_usd']:.6f})" if t["memory_cost_usd"] else "")
        + f", {t['elapsed_s']} s"
    )
    print(
        f"Trace: {path.relative_to(ROOT)}; stage 3 so far "
        f"${spent + run.cost_usd:.4f} of ${settings.stop_at_usd:.2f}"
    )


if __name__ == "__main__":
    main()

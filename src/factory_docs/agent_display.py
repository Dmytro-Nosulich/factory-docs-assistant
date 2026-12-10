"""Print one agent request as `make agent` shows it (S3-04 to S3-12; moved here in S3-15, so the
`make run-agent` sample dialogs print the same lines).

The MCP server start, the answer, each step with its tool calls, review-ticket actions, each
search, the citation check, the memory shown and written, the session, the stop reason with
tokens and cost, and the trace path with the stage 3 spending.
"""

from collections.abc import Sequence

from factory_docs.agent_request import RequestResult
from factory_docs.config import ROOT
from factory_docs.faults import Fault


def print_request(
    question: str,
    result: RequestResult,
    faults: Sequence[Fault],
    spent_before: float,
    stop_at_usd: float,
) -> None:
    """spent_before: the stage 3 spending before this request; the last line adds its cost."""
    run, tickets, path = result.run, result.tickets, result.trace_path
    mcp = run.trace["mcp"]
    print(
        f"\nMCP server {mcp['server']} {mcp['version']} started in {mcp['start_s']} s with groups "
        f"{', '.join(result.groups)}; tools {', '.join(mcp['tools_allowed'])}"
        + (f" (ignored: {', '.join(mcp['tools_ignored'])})" if mcp["tools_ignored"] else "")
    )
    if faults:
        print(f"Injected faults: {', '.join(f.describe() for f in faults)}")
    print(f"Question: {question}\n")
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
        f"Trace: {shown(path)}; stage 3 so far "
        f"${spent_before + run.cost_usd:.4f} of ${stop_at_usd:.2f}"
    )


def shown(path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)

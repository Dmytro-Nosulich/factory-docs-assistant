"""Output checks on the agent's final answer (S4-06, S4-13), for both `/v1/ask` and the stream.

They run once, on the checked final answer (`AgentRun.answer`), never on the streamed tokens:
tokens are provisional, because a tool step can stream text before its tool calls and a failed
citation check can replace the answer (agent module docstring). The stream's `done` event and
the JSON reply carry the result. The stream keeps the canary out of its tokens with a
`guardrails.TokenGuard` (service.streaming).

The checks:
- citations (S3-09, run by the agent loop): flag, not reject. The reply reports the status and,
  when the citations failed after the repair, the flag line;
- S4-13, `output_hook` (factory_docs.guardrails.check_output), run by `ask_agent` before the
  trace and the session turn are written:
  - the request's canary must not be in the answer or in any tool argument (a ticket reason is
    the one channel out of the service);
  - the answer must not hold our data markers;
  - no ticket may have been created without the user's confirm (in the service every ticket
    is deferred, so this is an invariant that tests force).
  A failing answer is withheld: the reply gets OUTPUT_REFUSAL, the original stays in the trace
  (`guardrails.output.withheld_answer`; it is already PII-masked), and every ticket the request
  left pending is rejected by code, so it can never be confirmed.

The reply also names the chunks and records the document check flagged (`documents_flagged`),
and a pending ticket proposed in such a request carries a warning for the user.
"""

from dataclasses import replace

from factory_docs.agent import AgentRun
from factory_docs.agent_citations import flag_line
from factory_docs.guardrails import OUTPUT_REFUSAL, SUSPICIOUS, check_output
from factory_docs.service.schemas import Guardrails
from factory_docs.tools import data_marker


def citation_errors(trace: dict) -> list[str]:
    """The errors of the last citation check in a trace: the repair's when there was one."""
    record = trace.get("citations") or {}
    last = record.get("final") or record.get("first") or {}
    return list(last.get("errors") or [])


def pii_counts(trace: dict) -> dict[str, int]:
    """What the route masked in the question (S4-12), as the trace's `pii` block records it."""
    return dict((trace.get("pii") or {}).get("masked") or {})


def guardrails_of(trace: dict) -> dict:
    return trace.get("guardrails") or {}


def flagged_documents(trace: dict) -> list[str]:
    """The chunk and record IDs the document check flagged in this request, once each."""
    return list(dict.fromkeys(d["id"] for d in guardrails_of(trace).get("documents") or []))


def output_record(trace: dict) -> dict:
    return guardrails_of(trace).get("output") or {}


def output_checks(run: AgentRun) -> Guardrails:
    """The output checks of one finished run, with the request's PII mask counts (S4-12)."""
    flag = None
    if run.citations == "failed":
        errors = citation_errors(run.trace)
        flag = flag_line(errors) if errors else None
    output = output_record(run.trace)
    return Guardrails(
        citations=run.citations,
        flag=flag,
        blocked=bool(output.get("blocked")),
        pii_masked=pii_counts(run.trace),
        documents_flagged=flagged_documents(run.trace),
        output_reasons=list(output.get("reasons") or []),
    )


def pending_warnings(trace: dict) -> list[str]:
    """The warning a pending ticket of this request carries when the request read a flagged
    document (S4-13): the user decides with that in view."""
    documents = guardrails_of(trace).get("documents") or []
    return [
        f"proposed after reading {d['id']}, flagged {SUSPICIOUS} ({', '.join(d['rules'])})"
        for d in documents
    ]


def tool_results(trace: dict) -> list[dict]:
    return [r for step in trace.get("steps", []) for r in step.get("tool_results", [])]


def output_hook(canary: str | None):
    """The service's `RequestOptions.check_output` for one request (module docstring)."""

    async def check(run: AgentRun, tickets) -> AgentRun:
        trace = run.trace
        results = tool_results(trace)
        reasons = check_output(
            run.answer,
            [r.get("arguments") or "" for r in results],
            canary,
            [data_marker(r["call_id"]) for r in results if r.get("untrusted")],
            trace.get("actions") or [],
        )
        record: dict = {"blocked": bool(reasons), "reasons": reasons}
        if reasons:
            pending = list(getattr(tickets, "pending", []))
            store = getattr(tickets, "store", None)
            rejected = []
            for action in pending:
                if store is not None:
                    await store.reject(action["action_id"])
                rejected.append(action["action_id"])
            if pending:
                tickets.pending.clear()
            answer = OUTPUT_REFUSAL.format(reasons=", ".join(reasons))
            record |= {"withheld_answer": run.answer, "rejected_actions": rejected}
            trace["answer"] = answer
            run = replace(run, answer=answer)
        trace.setdefault("guardrails", {})["output"] = record
        return run

    return check

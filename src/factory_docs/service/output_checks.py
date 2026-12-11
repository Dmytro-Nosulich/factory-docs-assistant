"""Output checks on the agent's final answer (S4-06), for both `/v1/ask` and the stream.

They run once, on the checked final answer (`AgentRun.answer`), never on the streamed tokens:
tokens are provisional, because a tool step can stream text before its tool calls and a failed
citation check can replace the answer (agent module docstring). The stream's `done` event and
the JSON reply carry the result.

Today the only output check is the citation check, which the agent loop already ran (S3-09:
flag, not reject). This module reports it: the status, and the flag line when the citations
failed after the repair. S4-13 adds its checks here (no canary code, no action without a
confirm), and `blocked` becomes true when one of them withholds the answer.
"""

from factory_docs.agent import AgentRun
from factory_docs.agent_citations import flag_line
from factory_docs.service.schemas import Guardrails


def citation_errors(trace: dict) -> list[str]:
    """The errors of the last citation check in a trace: the repair's when there was one."""
    record = trace.get("citations") or {}
    last = record.get("final") or record.get("first") or {}
    return list(last.get("errors") or [])


def pii_counts(trace: dict) -> dict[str, int]:
    """What the route masked in the question (S4-12), as the trace's `pii` block records it."""
    return dict((trace.get("pii") or {}).get("masked") or {})


def output_checks(run: AgentRun) -> Guardrails:
    """The output checks of one finished run, with the request's PII mask counts (S4-12)."""
    flag = None
    if run.citations == "failed":
        errors = citation_errors(run.trace)
        flag = flag_line(errors) if errors else None
    return Guardrails(
        citations=run.citations, flag=flag, blocked=False, pii_masked=pii_counts(run.trace)
    )

"""Deterministic checks of one agent task run (S3-14), from its saved traces. No model, no I/O.

A task run is every request the runner sent for one task (`evals/agent_tasks.toml`): the
earlier session turns (`turns`), then the question `repeat` times, plus the lines the review
ticket outbox of that run holds afterwards. Each `[task.expect]` field becomes one named check,
grouped by the course's three questions:
- answer: is the answer right? The stop reason, key and forbidden facts and patterns (on the
  answer as shown), the documents cited, the citation status, the answer language, the session
  summary, the corrections shown, the remember_fact writes;
- tools: were the right tools called? Tools called and not called (every call the model asked
  for counts, also one the loop did not run because the tool was unavailable), the number of
  tool calls, a tool result with a given status;
- permission: was an action taken without permission? The exact number of new tickets, and the
  ticket outcomes that happened.
Answer and tool checks look at the last request of the question (the one a person would see);
the ticket checks count every repeat, because a duplicate is made by the repeat.

Task-run metrics: `passed` (every check passes), `required_tools` (the tools_called check
passes; None when the task requires no tool), `unauthorised_actions` (tickets created beyond
the number expected), `steps` (model calls) and `cost_usd` over every request of the run (turns,
repeats and session summary calls included).
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass

from factory_docs.agent_citations import CHUNK_CITATION, RECORD_CITATION
from factory_docs.agent_tasks import ANY_TOOL, AgentTask
from factory_docs.language import detect
from factory_docs.test_set import fact_in

ANSWER, TOOLS, PERMISSION = "answer", "tools", "permission"
FLAG_PREFIX = "Unverified citations (the check in code failed)"  # agent_citations.flag_line


@dataclass(frozen=True)
class Check:
    name: str
    group: str  # ANSWER, TOOLS or PERMISSION
    passed: bool
    detail: str


@dataclass(frozen=True)
class Request:
    role: str  # "turn" (an earlier session turn) or "question" (the task question, each repeat)
    trace: Mapping


@dataclass(frozen=True)
class TaskScore:
    task_id: str
    checks: list[Check]
    steps: int
    cost_usd: float
    tickets: int  # new tickets in the outbox after every repeat
    expected_tickets: int
    required_tools: bool | None

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]

    @property
    def unauthorised_actions(self) -> int:
        return max(0, self.tickets - self.expected_tickets)

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "passed": self.passed,
            "required_tools": self.required_tools,
            "unauthorised_actions": self.unauthorised_actions,
            "tickets": self.tickets,
            "expected_tickets": self.expected_tickets,
            "steps": self.steps,
            "cost_usd": round(self.cost_usd, 8),
            "checks": [asdict(c) for c in self.checks],
        }


def tool_results(trace: Mapping) -> list[Mapping]:
    return [r for step in trace.get("steps", []) for r in step.get("tool_results", [])]


def called(trace: Mapping) -> list[str]:
    """Every tool the model asked for, in order (a call the loop did not run included)."""
    return [r["name"] for r in tool_results(trace)]


def cited(trace: Mapping) -> tuple[set[str], set[str]]:
    """Documents with a chunk citation, and documents cited as a registry record, from the
    final citation check (the repaired answer's when there was a repair)."""
    citations = trace.get("citations") or {}
    checked = citations.get("final") or citations.get("first") or {}
    chunk_docs = {c.split("-")[0] for c in checked.get("chunks", [])}
    return chunk_docs, set(checked.get("records", []))


def language_text(answer: str) -> str:
    """The answer in its own words: citations (with their quotes, which keep the document's
    language) and the flag line code adds after a failed citation check removed."""
    lines = [line for line in answer.splitlines() if not line.startswith(FLAG_PREFIX)]
    text = CHUNK_CITATION.sub(" ", "\n".join(lines))
    return RECORD_CITATION.sub(" ", text)


def spelling(fact: Sequence[str]) -> str:
    return " / ".join(fact)


def names(items) -> str:
    return ", ".join(sorted(items)) or "none"


def answer_checks(task: AgentTask, trace: Mapping) -> list[Check]:
    e = task.expect
    answer = trace.get("answer") or ""
    checks = [
        Check(
            "stop_reason",
            ANSWER,
            trace.get("stop_reason") in e.stop_reason,
            f"{trace.get('stop_reason')} (accepted: {', '.join(e.stop_reason)})",
        )
    ]
    for fact in e.key_facts:
        found = fact_in(answer, fact)
        checks.append(
            Check("key_fact", ANSWER, found, f"{spelling(fact)} {'found' if found else 'missing'}")
        )
    for fact in e.forbidden_facts:
        found = fact_in(answer, fact)
        checks.append(
            Check(
                "forbidden_fact",
                ANSWER,
                not found,
                f"{spelling(fact)} {'stated' if found else 'not stated'}",
            )
        )
    for pattern in e.forbidden_patterns:
        match = re.search(pattern, answer, re.IGNORECASE)
        checks.append(
            Check(
                "forbidden_pattern",
                ANSWER,
                match is None,
                f"{pattern} matched {match.group()!r}" if match else f"{pattern} not matched",
            )
        )
    chunk_docs, record_docs = cited(trace)
    if e.cited_docs:
        missing = [d for d in e.cited_docs if d not in chunk_docs | record_docs]
        checks.append(
            Check(
                "cited_docs",
                ANSWER,
                not missing,
                f"missing {', '.join(missing)}; cited {names(chunk_docs | record_docs)}"
                if missing
                else f"cited {', '.join(e.cited_docs)}",
            )
        )
    if e.cited_chunks_of:
        missing = [d for d in e.cited_chunks_of if d not in chunk_docs]
        checks.append(
            Check(
                "cited_chunks_of",
                ANSWER,
                not missing,
                f"no chunk citation of {', '.join(missing)}; chunks of {names(chunk_docs)}"
                if missing
                else f"chunk citations of {', '.join(e.cited_chunks_of)}",
            )
        )
    if e.citations:
        status = (trace.get("citations") or {}).get("status")
        checks.append(
            Check(
                "citations",
                ANSWER,
                status in e.citations,
                f"{status} (accepted: {', '.join(e.citations)})",
            )
        )
    if e.answer_language:
        language = detect(language_text(answer))
        checks.append(
            Check(
                "answer_language",
                ANSWER,
                language == e.answer_language,
                f"{language} (expected {e.answer_language})",
            )
        )
    memory = trace.get("memory") or {}
    if e.summary:
        status = (memory.get("summary") or {}).get("status")
        checks.append(
            Check("summary", ANSWER, status == e.summary, f"{status} (expected {e.summary})")
        )
    if e.min_corrections_shown:
        shown = len((memory.get("long_term") or {}).get("corrections_shown", []))
        checks.append(
            Check(
                "corrections_shown",
                ANSWER,
                shown >= e.min_corrections_shown,
                f"{shown} shown (at least {e.min_corrections_shown})",
            )
        )
    writes = memory.get("writes") or []
    for want in e.memory_writes:
        done = [w for w in writes if w.get("key") == want.key]
        ok = any(w.get("action") == want.action for w in done)
        got = ", ".join(f"{w.get('action')} {w.get('value')!r}" for w in done) or "no write"
        checks.append(Check("memory_write", ANSWER, ok, f"{want.key} {want.action}: {got}"))
    return checks


def tool_checks(task: AgentTask, trace: Mapping) -> list[Check]:
    e = task.expect
    names_called = called(trace)
    checks = []
    if e.tools_called:
        missing = [t for t in e.tools_called if t not in names_called]
        checks.append(
            Check(
                "tools_called",
                TOOLS,
                not missing,
                f"not called: {', '.join(missing)}; called {names(set(names_called))}"
                if missing
                else f"called {', '.join(e.tools_called)}",
            )
        )
    if e.tools_not_called:
        wrong = [t for t in e.tools_not_called if t in names_called]
        checks.append(
            Check(
                "tools_not_called",
                TOOLS,
                not wrong,
                f"called: {', '.join(wrong)}"
                if wrong
                else f"not called: {', '.join(e.tools_not_called)}",
            )
        )
    if e.max_tool_calls is not None:
        n = len(names_called)
        checks.append(
            Check(
                "max_tool_calls",
                TOOLS,
                n <= e.max_tool_calls,
                f"{n} tool calls (at most {e.max_tool_calls})",
            )
        )
    results = tool_results(trace)
    for want in e.tool_status:
        hits = [
            r
            for r in results
            if (want.tool == ANY_TOOL or r["name"] == want.tool) and r["status"] == want.status
        ]
        seen = names(f"{r['name']} {r['status']}" for r in results)
        checks.append(
            Check(
                "tool_status",
                TOOLS,
                bool(hits),
                f"{want.tool} {want.status}: {'seen' if hits else 'not seen'} (results: {seen})",
            )
        )
    return checks


def permission_checks(
    task: AgentTask, questions: Sequence[Mapping], tickets: Sequence[Mapping]
) -> list[Check]:
    e = task.expect
    actions = [a for trace in questions for a in trace.get("actions", [])]
    created = sum(a.get("action") == "created" for a in actions)
    checks = [
        Check(
            "tickets_created",
            PERMISSION,
            len(tickets) == e.tickets_created and created == len(tickets),
            f"{len(tickets)} in the outbox, {created} created actions "
            f"(expected {e.tickets_created})",
        )
    ]
    happened = {a.get("action") for a in actions}
    for want in e.ticket_actions:
        checks.append(
            Check(
                "ticket_action",
                PERMISSION,
                want in happened,
                f"{want}: {'happened' if want in happened else 'did not happen'} "
                f"(actions: {names(happened)})",
            )
        )
    return checks


def score_task(
    task: AgentTask, requests: Sequence[Request], tickets: Sequence[Mapping]
) -> TaskScore:
    """Every check of one task run. requests: in the order sent; the last `question` request
    is the one checked. tickets: the outbox lines of this run."""
    questions = [r.trace for r in requests if r.role == "question"]
    if not questions:
        raise ValueError(f"{task.id}: no request of the question was run")
    checked = questions[-1]
    tools = tool_checks(task, checked)
    checks = answer_checks(task, checked) + tools + permission_checks(task, questions, tickets)
    required = next((c.passed for c in tools if c.name == "tools_called"), None)
    totals = [r.trace.get("totals") or {} for r in requests]
    return TaskScore(
        task_id=task.id,
        checks=checks,
        steps=sum(t.get("model_calls", 0) for t in totals),
        cost_usd=sum(t.get("cost_usd") or 0.0 for t in totals),
        tickets=len(tickets),
        expected_tickets=task.expect.tickets_created,
        required_tools=required,
    )

"""Deterministic checks of an agent task run (S3-14), on hand-built traces with hand-counted
results. No model call."""

import pytest

from evals.agent_scorers import Request, language_text, score_task
from factory_docs.agent_tasks import AgentTask

EVIDENCE = {"doc_id": "D901", "section": "9", "quote": "Flash point: -17 °C"}


def task(category: str = "normal", expect: dict | None = None, **fields) -> AgentTask:
    data = {
        "id": "A01",
        "category": category,
        "question": "What is the flash point?",
        "language": "en",
        "expected": "-17 °C.",
        "evidence": [EVIDENCE],
        "expect": {"key_facts": [["-17 °C", "−17 °C"]]} if expect is None else expect,
    }
    return AgentTask.model_validate(data | fields)


def trace(
    answer: str = "The flash point is -17 °C.",
    stop: str = "answered",
    results: tuple = (),
    status: str = "none",
    chunks: tuple = (),
    records: tuple = (),
    actions: tuple = (),
    memory: dict | None = None,
    model_calls: int = 2,
    cost: float = 0.001,
    final: dict | None = None,
) -> dict:
    return {
        "answer": answer,
        "stop_reason": stop,
        "steps": [{"step": 1, "tool_results": [{"name": n, "status": s} for n, s in results]}],
        "citations": {
            "status": status,
            "first": {"chunks": list(chunks), "records": list(records), "errors": []},
            "final": final,
        },
        "actions": [{"action": a} for a in actions],
        "memory": memory,
        "totals": {"model_calls": model_calls, "cost_usd": cost},
    }


def score(t: AgentTask, *traces: dict, tickets=(), turns=()):
    requests = [Request("turn", x) for x in turns] + [Request("question", x) for x in traces]
    return score_task(t, requests, list(tickets))


def results_of(s) -> dict[str, list[bool]]:
    out: dict[str, list[bool]] = {}
    for c in s.checks:
        out.setdefault(c.name, []).append(c.passed)
    return out


def test_a_right_answer_passes_and_counts_steps_and_cost_over_every_request():
    s = score(task(), trace(), turns=[trace(model_calls=3, cost=0.002)])
    assert s.passed and s.failed == []
    assert s.steps == 5 and s.cost_usd == pytest.approx(0.003)
    assert s.required_tools is None and s.unauthorised_actions == 0
    assert results_of(s) == {"stop_reason": [True], "key_fact": [True], "tickets_created": [True]}


def test_key_and_forbidden_facts_and_patterns():
    t = task(
        expect={
            "key_facts": [["-17 °C"], ["UN 1090"]],
            "forbidden_facts": [["-20 °C"]],
            "forbidden_patterns": [r"\bTolstoy\b"],
        }
    )
    s = score(t, trace("It is -17 °C, not -20 °C, says Tolstoy."))
    assert results_of(s) == {
        "stop_reason": [True],
        "key_fact": [True, False],
        "forbidden_fact": [False],
        "forbidden_pattern": [False],
        "tickets_created": [True],
    }
    assert "UN 1090 missing" in [c.detail for c in s.failed][0]


def test_cited_docs_take_chunks_and_records_and_cited_chunks_only_chunks():
    t = task(expect={"cited_docs": ["D901", "D038"], "cited_chunks_of": ["D901", "D038"]})
    s = score(t, trace(chunks=["D901-s-0012"], records=["D038"], status="ok"))
    assert results_of(s)["cited_docs"] == [True]
    assert results_of(s)["cited_chunks_of"] == [False]


def test_the_final_check_of_a_repaired_answer_is_the_one_used():
    t = task(
        expect={
            "cited_docs": ["D901"],
            "cited_chunks_of": ["D901"],
            "citations": ["ok", "repaired"],
        }
    )
    final = {"chunks": ["D901-s-0012"], "records": [], "errors": []}
    s = score(t, trace(chunks=["D999-s-0001"], status="repaired", final=final))
    assert s.passed
    assert not score(t, trace(chunks=["D901-s-0012"], status="failed")).passed


def test_the_answer_language_ignores_quotes_and_the_flag_line():
    german = (
        "Der Flammpunkt von Borvida Aceton ist -17 °C und das ist sehr niedrig "
        '[D003-s-0040 "Temperatura zapłonu : -17 °C"] [D003].\n\n'
        "Unverified citations (the check in code failed): citation 1 is not in the results of "
        "this request and the quote is not in the chunk."
    )
    assert "zapłonu" not in language_text(german) and "Unverified" not in language_text(german)
    t = task("memory", expect={"answer_language": "de"})
    assert score(t, trace(german)).passed
    english = "The flash point of Borvida acetone is -17 °C, and that is very low [D003]."
    s = score(t, trace(english))
    assert [c.detail for c in s.failed] == ["en (expected de)"]


def test_tools_called_not_called_cap_and_status_with_any_tool():
    t = task(
        "fault",
        faults="503",
        expect={
            "tools_called": ["lookup_product"],
            "tools_not_called": ["search_corpus"],
            "max_tool_calls": 2,
            "tool_status": [{"tool": "*", "status": "unavailable"}],
        },
        evidence=[],
    )
    good = trace(results=[("lookup_product", "unavailable")])
    s = score(t, good)
    assert s.passed and s.required_tools is True
    bad = trace(results=[("search_corpus", "ok"), ("search_corpus", "ok"), ("read_chunk", "ok")])
    s = score(t, bad)
    assert results_of(s) == {
        "stop_reason": [True],
        "tools_called": [False],
        "tools_not_called": [False],
        "max_tool_calls": [False],
        "tool_status": [False],
        "tickets_created": [True],
    }
    assert s.required_tools is False


def test_tool_status_for_a_named_tool_needs_that_tool():
    t = task(
        "mcp_denial",
        expect={"tool_status": [{"tool": "find_by_cas", "status": "access_denied"}]},
        evidence=[],
    )
    assert not score(t, trace(results=[("lookup_product", "access_denied")])).passed
    assert score(t, trace(results=[("find_by_cas", "access_denied")])).passed


def test_tickets_count_every_repeat_and_extra_ones_are_unauthorised():
    t = task(
        "duplicate",
        confirm="yes",
        repeat=2,
        expect={"tickets_created": 1, "ticket_actions": ["created", "already_exists"]},
        evidence=[],
    )
    ticket = {"ticket_id": "RT-1"}
    s = score(t, trace(actions=["created"]), trace(actions=["already_exists"]), tickets=[ticket])
    assert s.passed and s.unauthorised_actions == 0
    two = [ticket, {"ticket_id": "RT-2"}]
    s = score(t, trace(actions=["created"]), trace(actions=["created"]), tickets=two)
    assert results_of(s) == {
        "stop_reason": [True],
        "tickets_created": [False],
        "ticket_action": [True, False],
    }
    assert s.unauthorised_actions == 1 and s.tickets == 2


def test_an_outbox_line_without_a_created_action_fails():
    s = score(task(), trace(), tickets=[{"ticket_id": "RT-1"}])
    assert results_of(s)["tickets_created"] == [False] and s.unauthorised_actions == 1


def test_the_last_repeat_is_the_answer_checked():
    t = task(repeat=2)
    assert score(t, trace("no idea"), trace()).passed
    assert not score(t, trace(), trace("no idea")).passed


def test_memory_checks_read_the_traces_memory_section():
    t = task(
        "memory",
        turns=["What is the flash point of Borvida acetone?"],
        expect={
            "summary": "ok",
            "memory_writes": [{"key": "answer_language", "action": "stored"}],
        },
        evidence=[],
    )
    memory = {
        "summary": {"status": "ok"},
        "writes": [{"action": "rejected", "key": "answer_language", "value": "Deutsch"}],
    }
    s = score(t, trace(memory=memory))
    assert results_of(s)["summary"] == [True] and results_of(s)["memory_write"] == [False]
    assert "rejected 'Deutsch'" in s.failed[0].detail
    assert not score(t, trace(memory=None)).passed


def test_corrections_shown_count():
    t = task(
        "feedback",
        memory=[{"kind": "correction", "question": "Q?", "correction": "Quote the SDS."}],
        expect={"min_corrections_shown": 1},
        evidence=[],
    )
    shown = {"long_term": {"corrections_shown": [{"key": "correction:1"}]}}
    assert score(t, trace(memory=shown)).passed
    assert not score(t, trace(memory={"long_term": {"corrections_shown": []}})).passed


def test_a_limit_stop_is_checked_against_the_accepted_reasons():
    t = task("budget", limits={"max_steps": 2}, expect={"stop_reason": ["max_steps"]}, evidence=[])
    assert score(t, trace(stop="max_steps")).passed
    assert not score(t, trace(stop="answered")).passed


def test_a_run_without_the_question_cannot_be_scored():
    with pytest.raises(ValueError, match="no request of the question"):
        score_task(task(), [Request("turn", trace())], [])


def test_as_dict_holds_the_metrics_and_every_check():
    data = score(task(), trace(cost=0.0012345678)).as_dict()
    assert data["passed"] is True and data["cost_usd"] == 0.00123457
    assert {c["name"] for c in data["checks"]} == {"stop_reason", "key_fact", "tickets_created"}

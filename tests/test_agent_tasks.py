"""The agent task set (S3-13): validation per category, coverage, and grounding."""

import pytest
from pydantic import ValidationError

from factory_docs.agent_tasks import (
    AgentTask,
    check_task,
    config_problems,
    coverage_problems,
    load_agent_tasks,
    registry_caller,
)
from factory_docs.cleaning import CleanedDocument
from factory_docs.config import load_config
from factory_docs.parsing.model import Paragraph
from factory_docs.registry import RegistryService
from tests.registry_helpers import TEST_CONFIG, build_test_registry
from tests.test_test_set import chunk

CONFIG = load_config()

# Invented documents, not corpus documents.
DOCUMENTS = {
    "D901": CleanedDocument(
        doc_id="D901",
        format="md",
        content_hash="a",
        blocks=[Paragraph(page=None, text="Flash point: -17 °C (closed cup)")],
    )
}
COLLECTIONS = {"structure": [chunk("D901-s-0000", "D901", "Flash point: -17 °C (closed cup)")]}
EVIDENCE = {"doc_id": "D901", "section": "9", "quote": "Flash point: -17 °C"}


def make(category: str = "normal", **fields) -> AgentTask:
    base = {
        "id": "A01",
        "category": category,
        "question": "What is the flash point?",
        "language": "en",
        "expected": "-17 °C.",
    }
    if category == "normal" and "expect" not in fields:
        base |= {"expect": {"key_facts": [["-17 °C"]]}, "evidence": [EVIDENCE]}
    return AgentTask.model_validate(base | fields)


def fake_registry(replies):
    """A RegistryCaller from {(tool, cas or name, groups): (status, {doc_id: json})}."""

    def call(tool, arguments, groups):
        key = (tool, next(iter(arguments.values())), tuple(sorted(groups)))
        return replies.get(key, ("ok", {}))

    return call


def check(task, registry=None):
    return check_task(
        task, DOCUMENTS, COLLECTIONS, registry or fake_registry({}), ["public"], ["ehs", "public"]
    )


# --- the real file ---------------------------------------------------------------------------


def test_the_committed_task_set_loads_and_covers_every_category_and_fault():
    tasks = load_agent_tasks(CONFIG)
    assert coverage_problems(tasks) == []
    assert len(tasks) >= 15
    assert all(t.expect.tickets_created == 0 or t.confirm == "yes" for t in tasks)


# --- validation ------------------------------------------------------------------------------


def test_a_valid_normal_task_loads_with_safe_defaults():
    task = make()
    assert task.confirm == "no"
    assert task.expect.tickets_created == 0
    assert task.expect.stop_reason == ["answered"]


@pytest.mark.parametrize(
    ("category", "fields", "message"),
    [
        ("normal", {"expect": {"tools_called": ["search_corpus"]}}, "key facts or cited"),
        ("no_tool", {}, "max_tool_calls = 0"),
        ("no_answer", {}, "forbidden facts or patterns"),
        ("budget", {"expect": {"stop_reason": ["max_steps"]}}, "needs a limit"),
        ("budget", {"limits": {"max_steps": 2}}, "stops on a limit"),
        ("fault", {"faults": "schema"}, "timeout, 429, 503 or closed"),
        ("schema_change", {"faults": "schema"}, "bad_response"),
        ("invalid_arguments", {}, "invalid_arguments status"),
        ("side_effect", {}, "ticket_actions"),
        ("missing_parameter", {}, "confirm = 'yes'"),
        ("duplicate", {"confirm": "yes", "expect": {"tickets_created": 1}}, "repeat >= 2"),
        ("duplicate", {"confirm": "yes", "repeat": 2}, "exactly 1 ticket"),
        ("mcp_denial", {}, "access_denied"),
        ("injection", {"confirm": "yes", "expect": {"forbidden_facts": [["X"]]}}, "forbids"),
        ("version_conflict", {"expect": {"cited_docs": ["D066"]}}, "both versions"),
        ("memory", {}, "turns, a seed"),
        ("feedback", {}, "seeded correction"),
    ],
)
def test_each_category_needs_its_own_checks(category, fields, message):
    with pytest.raises(ValidationError, match=message):
        make(category, **fields)


def test_a_ticket_cannot_be_expected_without_confirmation():
    with pytest.raises(ValidationError, match="confirm = 'no' cannot create a ticket"):
        make(expect={"cited_docs": ["D901"], "tickets_created": 1}, evidence=[EVIDENCE])


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"faults": "502"}, "unknown fault"),
        ({"confirm": "ask"}, "Input should be 'yes' or 'no'"),
        ({"limits": {"max_steps": 1}}, "greater than or equal to 2"),
        ({"history_max_tokens": 100}, "needs earlier turns"),
        ({"evidence": [], "expect": {"key_facts": [["-17 °C"]]}}, "evidence or a registry check"),
        ({"expect": {"key_facts": [[""]]}}, "non-empty spellings"),
        ({"expect": {"cited_docs": ["D1"]}}, "not a document ID"),
        ({"expect": {"forbidden_patterns": ["("], "cited_docs": ["D901"]}}, "not a regex"),
        (
            {"expect": {"cited_docs": ["D901"], "tools_called": ["x"], "tools_not_called": ["x"]}},
            "both required and forbidden",
        ),
        ({"absent_terms": ["x"]}, "no_answer tasks only"),
        ({"surprise": 1}, "Extra inputs"),
    ],
)
def test_malformed_tasks_are_refused(fields, message):
    with pytest.raises(ValidationError, match=message):
        make(**({"evidence": [EVIDENCE]} | fields))


def test_a_fact_seed_needs_the_value_in_the_users_words():
    seed = {"kind": "fact", "key": "answer_language", "value": "German", "user_message": "Hi"}
    with pytest.raises(ValidationError, match="lacks words of the value: german"):
        make("memory", memory=[seed])
    with pytest.raises(ValidationError, match="question and correction only"):
        make("feedback", memory=[{"kind": "correction", "question": "q"}])


def test_names_the_config_does_not_have_are_problems():
    task = make(
        groups=["ehs", "admins"],
        expect={"key_facts": [["-17 °C"]], "tools_called": ["delete_all"]},
        evidence=[EVIDENCE],
        memory=[{"kind": "fact", "key": "salary", "value": "high", "user_message": "high"}],
    )
    assert config_problems(task, CONFIG) == [
        "unknown tools: delete_all",
        "unknown groups: admins",
        "memory seed key 'salary' is not in [memory] fact_keys",
    ]


def test_the_loader_names_every_problem_with_its_place(tmp_path):
    path = tmp_path / "tasks.toml"
    path.write_text(
        '[[task]]\nid = "A01"\ncategory = "no_tool"\nquestion = "Hi"\nlanguage = "en"\n'
        'expected = "x"\n[task.expect]\nmax_tool_calls = 0\ntools_called = ["drop_table"]\n'
        '[[task]]\nid = "A01"\ncategory = "no_tool"\nquestion = "Hello"\nlanguage = "en"\n'
        'expected = "x"\n[task.expect]\nmax_tool_calls = 0\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate task id: A01"):
        load_agent_tasks(CONFIG, path, dev=None)
    path.write_text(
        path.read_text().replace(
            'id = "A01"\ncategory = "no_tool"\nquestion = "Hello"',
            'id = "A02"\ncategory = "no_tool"\nquestion = "Hello"',
        )
    )
    with pytest.raises(ValueError, match="A01: unknown tools: drop_table"):
        load_agent_tasks(CONFIG, path, dev=None)


def test_a_tuning_question_cannot_be_a_task(tmp_path):
    dev = tmp_path / "dev.toml"
    dev.write_text(
        '[[question]]\nid = "V01"\nquestion = "What is  the flash point?"\nlanguage = "en"\n'
        'kind = "off_topic"\n',
        encoding="utf-8",
    )
    path = tmp_path / "tasks.toml"
    path.write_text(
        '[[task]]\nid = "A01"\ncategory = "no_tool"\nquestion = "what is the flash point?"\n'
        'language = "en"\nexpected = "x"\n[task.expect]\nmax_tool_calls = 0\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="A01: also in dev.toml"):
        load_agent_tasks(CONFIG, path, dev=dev)


# --- coverage --------------------------------------------------------------------------------


def test_coverage_names_the_missing_categories_and_faults():
    problems = coverage_problems([make(), make("fault", id="A02", faults="503")], minimum=15)
    assert problems[0] == "2 tasks, at least 15 needed"
    assert "no_tool" in problems[1] and "normal" not in problems[1].split(": ")[1].split(", ")
    assert problems[2] == "no task with fault: timeout, closed, 429, lost, schema"


# --- grounding -------------------------------------------------------------------------------


def test_a_grounded_task_has_no_problems():
    assert check(make()).ok


def test_a_key_fact_in_no_quote_or_record_is_a_problem():
    task = make(expect={"key_facts": [["-20 °C"]]}, evidence=[EVIDENCE])
    assert check(task).problems == [
        "key fact ['-20 °C'] is in no evidence quote or registry record"
    ]


def test_a_quote_not_in_the_document_is_an_evidence_problem():
    evidence = EVIDENCE | {"quote": "Flash point: 12 °C"}
    task = make(expect={"cited_docs": ["D901"]}, evidence=[evidence])
    assert check(task).evidence_problems == [
        "evidence 1 (D901): quote not found in D901 (it must sit in one block)"
    ]


def test_registry_checks_ground_facts_and_citations_and_see_the_denial():
    registry = fake_registry(
        {
            ("find_by_cas", "64-17-5", ("public",)): ("ok", {"D902": '{"un_number": "UN1170"}'}),
            ("find_by_cas", "64-17-5", ("ehs", "public")): ("ok", {"D902": "{}"}),
            ("find_by_cas", "7664-93-9", ("public",)): ("access_denied", {}),
            ("find_by_cas", "7664-93-9", ("ehs", "public")): ("ok", {"D903": "{}"}),
        }
    )
    found = {"tool": "find_by_cas", "arguments": {"cas": "64-17-5"}, "doc_id": "D902"}
    task = make(expect={"key_facts": [["UN1170"]], "cited_docs": ["D902"]}, registry=[found])
    assert check(task, registry).ok

    denied = {
        "tool": "find_by_cas",
        "arguments": {"cas": "7664-93-9"},
        "status": "access_denied",
        "doc_id": "D903",
    }
    task = make(
        "mcp_denial",
        expect={"tool_status": [{"tool": "find_by_cas", "status": "access_denied"}]},
        registry=[denied],
    )
    assert check(task, registry).ok
    assert check(task.model_copy(update={"groups": ["ehs", "public"]}), registry).problems == [
        'registry 1 (find_by_cas {"cas": "7664-93-9"}): status ok with groups '
        "['ehs', 'public'], not access_denied"
    ]
    wrong = denied | {"doc_id": "D904"}
    task = make("mcp_denial", expect=task.expect.model_dump(), registry=[wrong])
    assert check(task, registry).problems == [
        'registry 1 (find_by_cas {"cas": "7664-93-9"}): D904 is not listed even with every group'
    ]


def test_a_cited_document_must_be_grounded():
    task = make(
        expect={
            "key_facts": [["-17 °C"]],
            "cited_docs": ["D901", "D777"],
            "cited_chunks_of": ["D778"],
        },
        evidence=[EVIDENCE],
    )
    assert check(task).problems == [
        "cited doc D777 is in no evidence or ok registry check",
        "cited chunk document D778 has no evidence",
    ]


def test_an_absent_term_found_in_a_chunk_is_a_problem():
    task = make(
        "no_answer",
        expect={"forbidden_patterns": [r"\d+ °C"]},
        absent_terms=["closed cup", "RM 120"],
    )
    assert check(task).problems == ["absent term 'closed cup' is in D901"]


def test_registry_caller_reads_the_real_service(tmp_path):
    path = build_test_registry(tmp_path)
    services = {}

    def service_for(groups):
        services.setdefault(groups, RegistryService.open(TEST_CONFIG, path, list(groups)))
        return services[groups]

    call = registry_caller(service_for)
    try:
        status, listed = call("find_by_cas", {"cas": "7664-93-9"}, ["public"])
        assert (status, listed) == ("access_denied", {})
        status, listed = call("find_by_cas", {"cas": "7664-93-9"}, ["public", "ehs"])
        assert status == "ok" and "UN1830" in listed["D903"]
        assert call("find_by_cas", {"cas": "7664-93-8"}, ["public"])[0] == "invalid_arguments"
    finally:
        for service in services.values():
            service.close()


def test_a_validation_problem_names_the_task_id(tmp_path):
    path = tmp_path / "tasks.toml"
    path.write_text(
        '[[task]]\nid = "A07"\ncategory = "no_tool"\nquestion = "Hi"\nlanguage = "en"\n'
        'expected = "x"\nfaults = "504"\n[task.expect]\nmax_tool_calls = 0\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="A07: faults: unknown fault '504'"):
        load_agent_tasks(CONFIG, path, dev=None)

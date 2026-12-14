"""The benefit comparison (S5-02): the question set, the timing sheet, the manual baseline, and
the scoring, summary, report section and service run of evals/benefit.py."""

import asyncio

import httpx
import pytest

from evals import bench_run
from evals import benefit as ev
from factory_docs.benefit import (
    BENEFIT_SET,
    MANUAL,
    ManualAnswer,
    ManualBaseline,
    ManualSession,
    load_benefit_set,
    load_manual,
    sheet,
    template,
)
from factory_docs.config import ROOT, load_config
from factory_docs.retrieval_eval import replace_section
from tests.agent_helpers import ScriptedClient, text_turn
from tests.test_service import (
    KEYS,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
)

QUESTION = """
[[question]]
id = "{id}"
question = "{text}"
language = "en"
category = "{category}"
expected_answer = "It is 5."
key_facts = [["5"]]

[[question.evidence]]
doc_id = "D001"
section = "S"
quote = "{quote}"
"""


def write_set(tmp_path, *blocks):
    path = tmp_path / "set.toml"
    path.write_text("".join(blocks), encoding="utf-8")
    return path


def block(id="B01", text="What is X?", category="answerable", quote="X is 5"):
    return QUESTION.format(id=id, text=text, category=category, quote=quote)


@pytest.fixture(scope="module")
def questions():
    return load_benefit_set()


def test_the_committed_set_has_ten_answerable_held_out_questions(questions):
    assert [q.id for q in questions] == [f"B{n:02d}" for n in range(1, 11)]
    assert {q.category.value for q in questions} == {"answerable"}
    assert {q.language for q in questions} == {"en", "uk"}


def test_config_points_at_the_committed_files():
    benefit = load_config().benefit
    assert ROOT / benefit.questions == BENEFIT_SET
    assert ROOT / benefit.manual == MANUAL
    assert benefit.max_seconds == 600


def test_a_valid_set_loads(tmp_path):
    path = write_set(tmp_path, block(), block(id="B02", text="What is Y?", quote="Y is 5"))
    assert [q.id for q in load_benefit_set(path, others=None)] == ["B01", "B02"]


@pytest.mark.parametrize(
    ("blocks", "message"),
    [
        ([block(id="T01")], "B"),
        ([block(category="similar_doc")], "wrong_docs"),
        ([block(), block(text="Other?", quote="other")], "duplicate question id: B01"),
    ],
)
def test_an_invalid_set_is_refused(tmp_path, blocks, message):
    with pytest.raises(ValueError, match=message):
        load_benefit_set(write_set(tmp_path, *blocks), others=None)


def test_a_question_or_quote_of_another_set_is_refused(tmp_path):
    other = tmp_path / "other.toml"
    other.write_text(
        block(id="T01", text="What  is X?", quote="unrelated")
        + block(id="T02", text="Unrelated?", quote="Y   is 5"),
        encoding="utf-8",
    )
    path = write_set(tmp_path, block(), block(id="B02", text="What is Y?", quote="Y is 5"))
    with pytest.raises(ValueError) as error:
        load_benefit_set(path, others=[other])
    assert "B01: question also in other.toml" in str(error.value)
    assert "B02: evidence D001 quote also in other.toml" in str(error.value)


def test_the_real_other_sets_are_checked(tmp_path):
    path = write_set(tmp_path, block(text="Jaka jest temperatura zapłonu acetonu Borvida?"))
    with pytest.raises(ValueError, match="B01: question also in test_set.toml"):
        load_benefit_set(path)


def test_the_sheet_shows_questions_and_no_labels(questions):
    text = sheet(questions, 600)
    assert "10 minutes" in text
    for q in questions:
        assert q.question in text
        assert q.expected_answer not in text
        for e in q.evidence:
            assert e.quote not in text
            assert e.doc_id not in text
        assert not q.notes or q.notes not in text


def test_the_committed_manual_file_loads(questions):
    manual = load_manual(MANUAL, questions, 600)
    assert [a.id for a in manual.answer] == [q.id for q in questions]


def test_the_template_round_trips(tmp_path, questions):
    path = tmp_path / "manual.toml"
    path.write_text(template(questions), encoding="utf-8")
    manual = load_manual(path, questions, 600)
    assert not any(a.timed for a in manual.answer)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('id = "B10"', 'id = "B01"', "exactly the questions"),
        (
            "minutes = 0   # 0 = not timed yet\nfound",
            "minutes = 11\nfound",
            "11 min is over the 10 min cap",
        ),
        ("found = false", "found = true", "needs the answer and the doc_id"),
    ],
)
def test_a_bad_manual_file_is_refused(tmp_path, questions, old, new, message):
    path = tmp_path / "manual.toml"
    path.write_text(template(questions).replace(old, new, 1), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_manual(path, questions, 600)


# --- the comparison (evals/benefit.py) ------------------------------------------------------


def two_questions(tmp_path):
    """B01: one fact in D001; B02: two facts in D001 (or D003)."""
    b2 = block(id="B02", text="What is Y?", quote="Y is 5 and 7").replace(
        'key_facts = [["5"]]', 'key_facts = [["5"], ["7", "seven"]]'
    )
    b2 += '\n[[question.evidence]]\ndoc_id = "D003"\nsection = "S"\nquote = "Y: 5, 7"\n'
    return load_benefit_set(write_set(tmp_path, block(), b2), others=None)


def manual(*rows):
    return ManualBaseline(
        session=ManualSession(date="2026-12-14", person="the author", setup="a computer"),
        answer=[ManualAnswer(**row) for row in rows],
    )


def record(qid, text, e2e, cost=0.002, status="done", stop="answered", citations="ok"):
    return {
        "query_id": qid,
        "status": status,
        "client": {"e2e_s": e2e},
        "answer": {"stop_reason": stop, "citations": citations, "cost_usd": cost, "text": text},
    }


def test_cited_docs_reads_chunk_and_registry_citations():
    text = 'Flash point -17 °C [D003-s-0017 "Temperatura zapłonu : -17 °C"]; UN 1090 [D038, D039].'
    assert ev.cited_docs(text) == {"D003", "D038", "D039"}
    assert ev.cited_docs("No citation here.") == set()


def test_the_person_is_correct_only_with_every_fact_and_an_evidence_document(tmp_path):
    q1, q2 = two_questions(tmp_path)
    right = ManualAnswer(id="B02", minutes=3, found=True, answer="5 and seven", doc_id="D003")
    half = right.model_copy(update={"answer": "5"})
    elsewhere = right.model_copy(update={"doc_id": "D009"})
    assert ev.score_human(q2, right) == {"facts": [True, True], "source": True, "correct": True}
    assert ev.score_human(q2, half)["correct"] is False
    assert ev.score_human(q2, elsewhere) == {
        "facts": [True, True],
        "source": False,
        "correct": False,
    }
    not_found = ManualAnswer(id="B01", minutes=10)
    assert ev.score_human(q1, not_found)["correct"] is False


@pytest.mark.parametrize(
    ("change", "correct"),
    [
        ({}, True),
        ({"text": "It is 5 [D009]."}, False),  # cites another document
        ({"text": "It is 5."}, False),  # cites nothing
        ({"citations": "failed"}, False),  # the citation check failed
        ({"stop": "max_steps"}, False),  # a partial answer
        ({"status": "timeout"}, False),
        ({"text": "It is 4 [D001]."}, False),  # the fact is missing
    ],
)
def test_the_service_is_correct_only_answered_cited_verified_and_complete(
    tmp_path, change, correct
):
    q1 = two_questions(tmp_path)[0]
    args = {"text": "It is 5 [D001].", "citations": "ok", "stop": "answered", "status": "done"}
    args.update(change)
    assert ev.score_service(q1, record("B01", e2e=1.0, **args))["correct"] is correct


def test_the_persons_cost_is_their_time_at_the_cited_labour_cost():
    b = load_config().benefit
    assert ev.usd_per_hour(b) == pytest.approx(34.9 * 1.0820)
    assert ev.human_cost(300, b) == pytest.approx(300 / 3600 * 34.9 * 1.0820)


def test_summary_counts_by_hand(tmp_path):
    questions = two_questions(tmp_path)
    person = manual(
        {"id": "B01", "minutes": 2, "found": True, "answer": "5", "doc_id": "D001"},
        {"id": "B02", "minutes": 6, "found": True, "answer": "only 5", "doc_id": "D002"},
    )
    run = {
        "requests": [
            record("B01", "5 [D001]", 4.0, cost=0.002),
            record("B02", "5 and 7 [D003-s-0001]", 6.0, cost=0.004),
            record("B01", "5 [D001]", 8.0, cost=0.003, citations="failed"),
            record("B02", "-", 99.0, cost=None, status="timeout"),
        ]
    }
    b = load_config().benefit
    sm = ev.summarize(questions, person, run, b)
    assert sm["human"]["correct"] == 1  # B02 misses "7"
    assert sm["human"]["minutes_total"] == 8
    assert sm["human"]["seconds_p50"] == 120  # nearest rank of [120, 360]
    assert sm["human"]["cost_mean_usd"] == pytest.approx(ev.human_cost(240, b))
    assert sm["service"] == {
        "requests": 4,
        "answered": 3,
        "correct": 2,  # B01 run 1 and B02 run 1
        "e2e_p50_s": 6.0,  # nearest rank of [4, 6, 8]
        "cost_mean_usd": pytest.approx(0.003),
    }
    assert sm["time_ratio"] == pytest.approx(20)
    assert [r["service_correct"] for r in sm["rows"]] == [1, 1]
    assert [r["service_e2e_p50_s"] for r in sm["rows"]] == [4.0, 6.0]

    run["settings"] = {"runs": 2}
    run["created_at"] = "2026-12-14T10:00:00+00:00"
    text = ev.section(sm, run, "evals/results/benefit/x.json", person, b)
    assert ev.START not in text and ev.END not in text  # update_section writes the markers
    report = replace_section(f"a\n{ev.START}\nold\n{ev.END}\nb\n", text, ev.START, ev.END)
    assert report.count(ev.START) == 1 and "old" not in report
    assert "| Correct with a source | 1/2 | 2/4 answers |" in text
    assert "| Time per answer, median | 2.0 min | 6.0 s |" in text
    assert "| B02 (en) | D001, D003 | 6 | no | 6.0 s | 1/2 |" in text
    assert "20 times as long" in text
    assert text.startswith("2 questions, answered by a person")


def test_a_benefit_run_keeps_the_answer_text_and_leaves_the_bench_runs_alone(tmp_path, monkeypatch):
    app = build(tmp_path, ScriptedClient([], forever=text_turn("It is 5.")))
    services = app.state.services
    services.ready, services.retriever = True, object()
    registry = tmp_path / "registry.sqlite"
    registry.write_bytes(b"")
    services.config = services.config.model_copy(
        update={"registry": services.config.registry.model_copy(update={"database": str(registry)})}
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("API_KEY", KEYS["demo"])
    monkeypatch.setattr(ev, "prices", lambda config: {"checked": "x", "models": {}})
    committed = sorted(bench_run.RESULTS_DIR.glob("*.json"))
    questions = two_questions(tmp_path)
    opts = ev.RunOptions(url="http://test", key="demo", runs=2, out_dir=tmp_path / "benefit")
    path = asyncio.run(ev.benefit_run(load_config(), questions, opts, httpx.ASGITransport(app=app)))

    run = ev.load_run(path)
    assert run["complete"] and run["settings"]["runs"] == 2
    assert [(r["run"], r["query_id"]) for r in run["requests"]] == [
        (1, "B01"),
        (1, "B02"),
        (2, "B01"),
        (2, "B02"),
    ]
    assert all(r["answer"]["text"] == "It is 5." for r in run["requests"])
    assert sorted(bench_run.RESULTS_DIR.glob("*.json")) == committed
    assert ev.latest_complete(tmp_path / "benefit") == path


RUN = ROOT / "evals" / "results" / "benefit" / "20261214T193916Z.json"


def committed_summary():
    config = load_config()
    questions = load_benefit_set()
    manual = load_manual(MANUAL, questions, config.benefit.max_seconds)
    return ev.summarize(questions, manual, ev.load_run(RUN), config.benefit)


def test_the_report_names_the_misses_of_the_committed_files():
    sm = committed_summary()
    person = [r["id"] for r in sm["rows"] if not r["human_correct"]]
    service = [
        (number, r["id"])
        for r in sm["rows"]
        for number, s in enumerate(r["service"], 1)
        if not s["correct"]
    ]
    assert person == ["B06", "B07"]
    assert service == [(1, "B02"), (2, "B04"), (1, "B08")]
    text = (ROOT / "REPORT.md").read_text(encoding="utf-8")
    body = text[text.index("## Benefit: the assistant against a person") :]
    body = body[: body.index("\n## ", 5)]
    assert f"**The person, {len(person)} of 10.**" in body
    assert f"**The service, {len(service)} of {sm['service']['requests']}.**" in body
    assert f"({len(service)} of 30 answers, against {len(person)} of 10)" in body
    for number, qid in service:
        assert f"{qid}, run {number}:" in body
    assert ev.latest_complete() == RUN

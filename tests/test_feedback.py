"""User feedback (S3-12): what a rating stores and logs, replacement, expiry and the cap of
corrections, which answer a rating targets, and a before / after pair of requests through
run_agent that shows a correction reaching the model and changing its answer. A tmp memory
dir, a fake clock and scripted model turns; no index and no model calls."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from agent_helpers import ScriptedClient, text_turn
from test_memory import (
    MEMORY_PROMPT,
    PRICES,
    WIDE,
    Clock,
    no_tools,
    run_remember,
    session_with,
    turn,
)

from factory_docs.agent import NO_MEMORY, run_agent
from factory_docs.config import load_config
from factory_docs.corpus_tools import agent_registry
from factory_docs.feedback import (
    LOG,
    FeedbackError,
    Target,
    correction_key,
    record_feedback,
    session_target,
    trace_target,
)
from factory_docs.memory import (
    CORRECTIONS_HEADER,
    LONG_TERM,
    LongTermStore,
    MemoryWriter,
    memory_block,
    memory_context,
    writer_for,
)
from factory_docs.prompts import load_prompt
from factory_docs.review_tickets import AlwaysNo, review_tickets_for

CONFIG = load_config()
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
QUESTION = "What is the flash point of Borvida acetone?"
BEFORE = "The flash point of Borvida acetone is -17 °C [D003]."
CORRECTION = "For SDS values I need the document itself, with a quote, not the registry."
TARGET = Target(
    QUESTION, BEFORE, {"session": None, "turn": None, "trace": "t.json", "request_id": "r1"}
)


@pytest.fixture
def clock():
    return Clock(T0)


@pytest.fixture
def store(tmp_path, clock):
    return LongTermStore(tmp_path / LONG_TERM, clock)


def give(store, tmp_path, rating="down", correction=CORRECTION, target=TARGET, clock=None):
    return record_feedback(
        store, tmp_path / LOG, target, rating, correction, CONFIG, clock or store.clock
    )


def log_lines(tmp_path) -> list[dict]:
    path = tmp_path / LOG
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --- what a rating stores and logs ----------------------------------------------------------


def test_a_down_rating_with_a_correction_is_stored_with_its_question_source_and_expiry(
    store, tmp_path
):
    record = give(store, tmp_path)

    [entry] = store.entries
    assert entry.kind == "correction" and entry.value == CORRECTION
    assert entry.key == correction_key(QUESTION)
    assert entry.about == {"question": QUESTION, "answer_start": BEFORE}
    assert entry.source == {"via": "make feedback", **TARGET.source}
    assert entry.created_at == "2026-11-30T12:00:00+00:00"
    assert entry.expires_at == (T0 + timedelta(days=CONFIG.memory.correction_ttl_days)).isoformat()
    assert record["stored"]["action"] == "stored" and record["stored"]["previous_value"] is None
    assert log_lines(tmp_path) == [record]
    # the file holds the same entry, so the next request sees it
    assert LongTermStore(store.path, store.clock).entries == [entry]


def test_an_up_rating_is_logged_only_and_the_store_is_unchanged(store, tmp_path):
    give(store, tmp_path)
    before = store.path.read_text(encoding="utf-8")
    record = give(store, tmp_path, rating="up", correction=None)

    assert record["stored"] is None
    assert store.path.read_text(encoding="utf-8") == before  # the correction is still there
    assert [r["rating"] for r in log_lines(tmp_path)] == ["down", "up"]


def test_an_up_rating_alone_creates_no_store_file(store, tmp_path):
    give(store, tmp_path, rating="up", correction=None)
    assert not store.path.exists() and len(log_lines(tmp_path)) == 1


def test_a_down_rating_with_no_text_is_stored_and_shown_as_rated_wrong(store, tmp_path):
    give(store, tmp_path, correction="  ")
    [entry] = store.entries
    assert entry.value == ""
    block = memory_block(store.entries, None)
    assert f'about "{QUESTION}"' in block and "rated wrong, no correction given" in block


@pytest.mark.parametrize(
    ("rating", "correction", "message"),
    [
        ("up", "It was wrong.", "goes with RATING=down"),
        ("sideways", None, "rating must be one of"),
        ("down", "x" * (CONFIG.memory.correction_max_chars + 1), "at most"),
    ],
)
def test_invalid_feedback_is_refused_and_nothing_is_written(
    store, tmp_path, rating, correction, message
):
    with pytest.raises(FeedbackError, match=message):
        give(store, tmp_path, rating=rating, correction=correction)
    assert not store.path.exists() and not (tmp_path / LOG).exists()


# --- replacement, expiry and the cap ---------------------------------------------------------


def test_the_same_question_in_other_case_and_punctuation_replaces_the_old_correction(
    store, tmp_path, clock
):
    give(store, tmp_path, correction="Quote the SDS.")
    clock.now = T0 + timedelta(days=1)
    same = Target("what is the flash point of BORVIDA acetone", BEFORE, TARGET.source)
    record = give(store, tmp_path, correction=CORRECTION, target=same)

    [entry] = store.entries
    assert entry.value == CORRECTION and entry.created_at.startswith("2026-12-01")
    assert record["stored"]["action"] == "replaced"
    assert record["stored"]["previous_value"] == "Quote the SDS."


@pytest.mark.anyio
async def test_a_different_question_keeps_its_own_correction_and_facts_are_untouched(
    store, tmp_path
):
    await run_remember(store, "Answer in German.", "answer_language", "German")
    give(store, tmp_path)
    give(store, tmp_path, target=Target("And its UN number?", "UN1090", TARGET.source))

    kinds = sorted(e.kind for e in store.entries)
    assert kinds == ["correction", "correction", "fact"]
    assert store.get("answer_language").value == "German"


def test_an_expired_correction_is_dropped_on_load(store, tmp_path, clock):
    give(store, tmp_path)
    clock.now = T0 + timedelta(days=CONFIG.memory.correction_ttl_days)
    reloaded = LongTermStore(store.path, clock)

    assert reloaded.entries == [] and [e.kind for e in reloaded.dropped] == ["correction"]
    assert memory_block(reloaded.entries, None) == NO_MEMORY


def test_the_cap_shows_the_newest_corrections_first(store, tmp_path, clock):
    for day in range(4):
        clock.now = T0 + timedelta(days=day)
        give(store, tmp_path, correction=f"c{day}", target=Target(f"Q{day}?", "A", {}))
    block = memory_block(store.entries, None, max_corrections=2)

    assert "c3" in block and "c2" in block and "c1" not in block and "c0" not in block
    assert block.index("c3") < block.index("c2")
    assert memory_block(store.entries, None).count("rated wrong") == 4  # None: all


@pytest.mark.anyio
async def test_a_block_with_no_corrections_is_the_s3_11_block(store, tmp_path):
    await run_remember(store, "Answer in German.", "answer_language", "German")
    assert CORRECTIONS_HEADER not in memory_block(store.entries, None)


# --- which answer is rated -------------------------------------------------------------------


def test_a_session_target_is_its_newest_kept_turn_or_the_turn_asked_for(tmp_path):
    session_with(tmp_path, turn(3), turn(4), folded=2).save()

    newest = session_target(tmp_path, "demo")
    assert (newest.question, newest.source["turn"]) == ("Question 4?", 4)
    assert session_target(tmp_path, "demo", 3).answer == turn(3).answer


def test_a_folded_turn_cannot_be_rated(tmp_path):
    session_with(tmp_path, turn(3), folded=2).save()
    with pytest.raises(FeedbackError, match="folded into the summary"):
        session_target(tmp_path, "demo", 1)
    with pytest.raises(FeedbackError, match="no turn 9"):
        session_target(tmp_path, "demo", 9)


def test_a_session_with_no_turns_cannot_be_rated(tmp_path):
    with pytest.raises(FeedbackError, match="no turns to rate"):
        session_target(tmp_path, "nobody")


def test_a_trace_target_gives_its_question_answer_and_request(tmp_path):
    path = tmp_path / "t.json"
    trace = {"kind": "agent_trace", "question": QUESTION, "answer": BEFORE, "request_id": "r9"}
    path.write_text(json.dumps(trace), encoding="utf-8")

    target = trace_target(path)
    assert (target.question, target.answer) == (QUESTION, BEFORE)
    assert target.source["request_id"] == "r9" and target.source["session"] is None


@pytest.mark.parametrize("content", ["not json", json.dumps({"kind": "other"}), json.dumps([1])])
def test_a_file_that_is_not_an_agent_trace_is_refused(tmp_path, content):
    path = tmp_path / "t.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(FeedbackError):
        trace_target(path)
    with pytest.raises(FeedbackError, match="no trace file"):
        trace_target(tmp_path / "missing.json")


# --- before and after: a correction changes the next answer ----------------------------------


@pytest.mark.anyio
async def test_a_correction_reaches_the_model_on_the_next_request_and_changes_its_answer(
    store, tmp_path
):
    """The `make agent` / `make feedback` / `make agent` flow, as two new requests (no session).
    The scripted model answers from the registry unless the user's correction is in its prompt,
    so the test shows what the model received before and after the feedback. The answers carry
    no citation, because this registry has no tools to cite (the citation check is S3-09's)."""
    before = "From the SDS registry: the flash point of Borvida acetone is -17 °C."
    after = "The safety data sheet itself says: Temperatura zapłonu : -17 °C."

    def model(client):
        def answer(_n):
            system = client.seen[-1][0]["content"]
            return text_turn(after if CORRECTION in system else before)

        return answer

    async def ask() -> tuple[str, str, dict]:
        writer = writer_for(CONFIG, store, QUESTION, "r")
        memory = memory_context(
            tmp_path, store, writer, max_corrections=CONFIG.memory.max_corrections_shown
        )
        client = ScriptedClient([])
        client.forever = model(client)
        run = await run_agent(
            QUESTION, client, no_tools(), MEMORY_PROMPT, WIDE, PRICES, memory=memory
        )
        return run.answer, client.seen[0][0]["content"], run.trace["memory"]

    first, first_system, first_memory = await ask()
    give(store, tmp_path, target=Target(QUESTION, first, TARGET.source))
    second, second_system, second_memory = await ask()

    assert first == before and CORRECTION not in first_system
    assert first_memory["long_term"]["corrections_shown"] == []
    assert CORRECTIONS_HEADER in second_system and f'about "{QUESTION}"' in second_system
    assert CORRECTION in second_system and f'you answered: "{before}"' in second_system
    assert second == after
    assert [c["value"] for c in second_memory["long_term"]["corrections_shown"]] == [CORRECTION]


def test_the_model_has_no_tool_that_writes_feedback(store, tmp_path):
    """Only `make feedback` writes corrections: no tool name in the agent's list mentions it."""
    tickets = review_tickets_for(CONFIG, AlwaysNo(), "Q", "r")
    writer = MemoryWriter(store, "Q", 90, {})
    with agent_registry(CONFIG, None, tickets, memory=writer) as registry:
        names = list(registry.tools)
    assert "remember_fact" in names  # the list is the full one
    assert not any("feedback" in n or "correct" in n for n in names)


@pytest.mark.anyio
async def test_agent_v6_renders_corrections_with_its_rule(store, tmp_path):
    v6 = load_prompt("agent", "v6")
    client = ScriptedClient([text_turn("Hi"), text_turn("Hi")])
    await run_agent("Hi", client, no_tools(), v6, WIDE, PRICES)
    give(store, tmp_path)
    memory = memory_context(tmp_path, store, writer_for(CONFIG, store, "Hi", "r"))
    await run_agent("Hi", client, no_tools(), v6, WIDE, PRICES, memory=memory)

    without, with_memory = (seen[0]["content"] for seen in client.seen)
    assert without.endswith(f"Memory:\n{NO_MEMORY}") and "{{" not in without
    assert "Never cite a correction." in with_memory and CORRECTION in with_memory

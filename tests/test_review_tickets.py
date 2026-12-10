"""create_review_ticket (S3-06): no ticket without confirmation, a question for a missing
parameter, one ticket after a duplicate call, a retried call or a lost connection, and the
confirmation outside the tool timeout. The repo's description file, a tmp outbox, scripted
model turns and a fake clock; no index and no model calls."""

import json
import threading
import time

import pytest
from agent_helpers import PROMPT, ScriptedClient, text_turn, tool_turn

from factory_docs.agent import Limits, Prices, partial_from_code, run_agent
from factory_docs.config import load_config
from factory_docs.corpus_tools import agent_registry
from factory_docs.faults import parse_faults, with_faults
from factory_docs.models import ToolCall
from factory_docs.review_tickets import (
    AskInTerminal,
    Outbox,
    TicketPreview,
    confirm_policy,
    idempotency_key,
    request_id_for,
    review_ticket_tool,
    review_tickets_for,
)
from factory_docs.tools import ToolRegistry

CONFIG = load_config()
PRICES = Prices(0.10, 0.50)
WIDE = Limits(max_steps=10, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)
QUESTION = "Open a review ticket for Kärcher RM 110: its flash point says not applicable."
PRODUCT = "Kärcher PressurePro Systempflege RM 110"
ARGS = {
    "product_name": PRODUCT,
    "reason": "The flash point is given as not applicable; please check.",
    "chunk_ids": ["D033-s-0012"],
}


class Policy:
    """A confirm policy that answers `answer` and records every preview it was shown."""

    def __init__(self, answer: bool, wait_s: float = 0.0):
        self.answer = answer
        self.wait_s = wait_s
        self.name = "yes" if answer else "no"
        self.previews: list[TicketPreview] = []
        self.threads: list[str] = []

    def __call__(self, preview: TicketPreview) -> bool:
        self.previews.append(preview)
        self.threads.append(threading.current_thread().name)
        if self.wait_s:
            time.sleep(self.wait_s)  # a person taking their time
        return self.answer


class Clock:
    """A fake clock that the fake sleep moves forward."""

    def __init__(self):
        self.now = 0.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


def make(tmp_path, policy, question=QUESTION, request_id=None, faults="", **registry_args):
    tickets = review_tickets_for(CONFIG, policy, question, request_id, tmp_path / "outbox.jsonl")
    tools = with_faults([review_ticket_tool(CONFIG, tickets)], parse_faults(faults))
    if "clock" not in registry_args:
        clock = Clock()
        registry_args |= {"clock": clock, "sleep": clock.sleep}
    registry = ToolRegistry(tools, **({"timeout_s": 5, "max_retries": 2} | registry_args))
    return tickets, registry


def ticket_call(n: int = 1, arguments: dict | None = None) -> ToolCall:
    data = ARGS if arguments is None else arguments
    return ToolCall(id=f"c{n}", name="create_review_ticket", arguments=json.dumps(data))


async def run(registry, n: int = 1, arguments: dict | None = None):
    result = await registry.run(ticket_call(n, arguments))
    return result, json.loads(result.content)


def outbox(tmp_path) -> list[dict]:
    return Outbox(tmp_path / "outbox.jsonl").tickets()


# --- no ticket without confirmation ---


@pytest.mark.anyio
async def test_no_ticket_is_written_without_confirmation(tmp_path):
    policy = Policy(False)
    tickets, registry = make(tmp_path, policy)
    first, body = await run(registry)
    assert first.status == "ok" and body["outcome"] == "declined" and body["ticket_id"] is None
    assert "do not say that a ticket was created" in body["message"]
    second, body = await run(
        registry, 2
    )  # the model asks again: the decline stands, nobody is asked
    assert body["outcome"] == "declined"
    assert outbox(tmp_path) == []
    assert len(policy.previews) == 1
    assert [a["asked"] for a in tickets.actions] == [True, False]


@pytest.mark.anyio
async def test_the_person_sees_every_field_before_saying_yes(tmp_path):
    policy = Policy(True)
    _, registry = make(tmp_path, policy)
    await run(registry)
    preview = policy.previews[0]
    assert (preview.product_name, preview.chunk_ids) == (PRODUCT, ["D033-s-0012"])
    text = preview.describe()
    assert PRODUCT in text and ARGS["reason"] in text and preview.ticket_id in text


@pytest.mark.anyio
async def test_the_model_cannot_confirm_a_ticket_itself(tmp_path):
    policy = Policy(False)
    _, registry = make(tmp_path, policy)
    result, body = await run(registry, arguments=ARGS | {"confirmed": True})
    assert result.status == "invalid_arguments" and "confirmed" in body["message"]
    assert policy.previews == [] and outbox(tmp_path) == []


@pytest.mark.anyio
async def test_a_declined_ticket_reaches_the_agent_and_the_trace(tmp_path):
    tickets, registry = make(tmp_path, Policy(False))
    client = ScriptedClient(
        [tool_turn(ticket_call()), text_turn("The ticket was not created: it was not confirmed.")]
    )
    with registry:
        agent = await run_agent(
            QUESTION, client, registry, PROMPT, WIDE, PRICES, actions=tickets.actions
        )
    told = json.loads(client.seen[1][-1]["content"])
    assert told["outcome"] == "declined"
    assert agent.stop_reason == "answered" and outbox(tmp_path) == []
    assert agent.trace["totals"]["actions"] == {"declined": 1}


@pytest.mark.parametrize(
    ("reply", "yes"),
    [("y", True), ("yes", True), (" YES ", True), ("", False), ("n", False), ("ok", False)],
)
def test_the_terminal_policy_takes_only_y_or_yes(reply, yes):
    shown: list[str] = []
    policy = AskInTerminal(read=lambda prompt: reply, write=shown.append)
    preview = TicketPreview("RT-1", "k", PRODUCT, "why", "normal", [], "outbox.jsonl")
    assert policy(preview) is yes
    assert PRODUCT in shown[0]


def test_the_terminal_policy_says_no_when_there_is_no_terminal():
    def no_terminal(prompt: str) -> str:
        raise EOFError

    shown: list[str] = []
    policy = AskInTerminal(read=no_terminal, write=shown.append)
    assert policy(TicketPreview("RT-1", "k", PRODUCT, "why", "normal", [], "o")) is False
    assert "not created" in shown[-1]


def test_policies_by_name():
    assert [confirm_policy(n).name for n in ("ask", "yes", "no")] == ["ask", "yes", "no"]
    with pytest.raises(ValueError, match="unknown confirm policy"):
        confirm_policy("maybe")


# --- a missing parameter: ask, do not guess ---


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arguments", "missing"),
    [
        ({"product_name": PRODUCT}, ["reason"]),
        ({"product_name": None, "reason": "check it"}, ["product_name"]),
        ({"product_name": "   ", "reason": "check it"}, ["product_name"]),
        ({}, ["product_name", "reason"]),
    ],
)
async def test_a_missing_parameter_asks_for_it_and_nothing_happens(tmp_path, arguments, missing):
    policy = Policy(True)
    tickets, registry = make(tmp_path, policy)
    result, body = await run(registry, arguments=arguments)
    assert result.status == "needs_input"
    assert all(name in body["message"] for name in missing)
    assert "Ask the user" in body["message"] and "do not guess" in body["message"]
    assert policy.previews == [] and outbox(tmp_path) == []
    assert tickets.actions == [{"action": "needs_input", "fields": missing}]


@pytest.mark.anyio
async def test_the_agent_gets_the_missing_parameter_text_and_asks_the_user(tmp_path):
    tickets, registry = make(tmp_path, Policy(True), question="Please open a review ticket.")
    question = "Which product should be reviewed, and why?"
    client = ScriptedClient(
        [
            tool_turn(ticket_call(arguments={"product_name": None, "reason": None})),
            text_turn(question),
        ]
    )
    with registry:
        agent = await run_agent(
            "Please open a review ticket.",
            client,
            registry,
            PROMPT,
            WIDE,
            PRICES,
            actions=tickets.actions,
        )
    told = json.loads(client.seen[1][-1]["content"])
    assert told["error"] == "needs_input" and "product_name, reason" in told["message"]
    assert agent.answer == question and agent.stop_reason == "answered"
    assert outbox(tmp_path) == []
    assert agent.trace["totals"]["actions"] == {"needs_input": 1}


def test_the_schema_lets_the_model_send_null_for_a_value_it_does_not_know():
    tickets = review_tickets_for(CONFIG, Policy(True), QUESTION)
    parameters = review_ticket_tool(CONFIG, tickets).spec()["function"]["parameters"]
    assert parameters["additionalProperties"] is False
    assert parameters.get("required", []) == []
    for name in ("product_name", "reason"):
        types = {option["type"] for option in parameters["properties"][name]["anyOf"]}
        assert types == {"string", "null"}
        assert "null if the user" in parameters["properties"][name]["description"]


# --- one ticket per idempotency key ---


@pytest.mark.anyio
async def test_a_confirmed_ticket_is_written_once_with_everything_the_team_needs(tmp_path):
    policy = Policy(True)
    _, registry = make(tmp_path, policy)
    result, body = await run(registry)
    assert result.status == "ok" and body["outcome"] == "created"
    [ticket] = outbox(tmp_path)
    assert ticket["ticket_id"] == body["ticket_id"] and ticket["ticket_id"].startswith("RT-")
    assert ticket["idempotency_key"] == body["idempotency_key"]
    assert (ticket["product_name"], ticket["reason"]) == (PRODUCT, ARGS["reason"])
    assert ticket["priority"] == "normal" and ticket["chunk_ids"] == ["D033-s-0012"]
    assert ticket["question"] == QUESTION and ticket["request_id"] == request_id_for(QUESTION)
    assert ticket["confirmed_by"] == "yes" and ticket["created_at"]


@pytest.mark.anyio
async def test_a_duplicate_call_in_one_request_writes_one_ticket(tmp_path):
    policy = Policy(True)
    tickets, registry = make(tmp_path, policy)
    _, first = await run(registry)
    reworded = {"product_name": "kärcher pressurepro systempflege RM-110", "reason": "Check it."}
    _, second = await run(registry, 2, reworded)  # same product, the reason in other words
    assert first["outcome"] == "created" and second["outcome"] == "already_exists"
    assert second["ticket_id"] == first["ticket_id"]
    assert len(outbox(tmp_path)) == 1 and len(policy.previews) == 1
    assert [a["action"] for a in tickets.actions] == ["created", "already_exists"]


@pytest.mark.anyio
async def test_the_same_question_sent_again_writes_one_ticket(tmp_path):
    _, registry = make(tmp_path, Policy(True))
    _, first = await run(registry)
    again = Policy(True)
    _, registry = make(tmp_path, again)  # a new request: a new handler, the same outbox
    _, second = await run(registry)
    assert second["outcome"] == "already_exists" and second["ticket_id"] == first["ticket_id"]
    assert len(outbox(tmp_path)) == 1 and again.previews == []


@pytest.mark.anyio
async def test_a_different_question_gets_its_own_ticket_unless_the_request_id_is_the_same(tmp_path):
    _, registry = make(tmp_path, Policy(True))
    await run(registry)
    _, registry = make(tmp_path, Policy(True), question="Flag RM 110 for the safety team.")
    _, body = await run(registry)
    assert body["outcome"] == "created" and len(outbox(tmp_path)) == 2
    for question in ("first wording", "second wording"):
        _, registry = make(tmp_path, Policy(True), question=question, request_id="req-7")
        await run(registry)
    assert len(outbox(tmp_path)) == 3


def test_the_key_ignores_case_punctuation_and_spacing_of_the_product_name():
    key = idempotency_key("r1", "Kärcher  RM-110")
    assert key == idempotency_key("r1", "kärcher rm 110")
    assert key != idempotency_key("r2", "kärcher rm 110")
    assert key != idempotency_key("r1", "kärcher rm 111")


# --- faults: a lost connection, a 503 ---


@pytest.mark.anyio
async def test_a_lost_connection_after_the_write_is_retried_and_finds_the_ticket(tmp_path):
    policy = Policy(True)
    tickets, registry = make(tmp_path, policy, faults="lost:1")
    result, body = await run(registry)
    assert result.status == "ok" and body["outcome"] == "already_exists"
    assert result.attempts == [
        {"error": "connection lost after the call", "wait_s": 1.0},
        {"error": None},
    ]
    assert len(outbox(tmp_path)) == 1 and len(policy.previews) == 1
    assert [a["action"] for a in tickets.actions] == ["created", "already_exists"]


@pytest.mark.anyio
async def test_a_connection_lost_every_time_says_it_is_unknown_and_writes_one_ticket(tmp_path):
    tickets, registry = make(tmp_path, Policy(True), faults="lost")
    result, body = await run(registry)
    assert result.status == "unavailable" and len(result.attempts) == 3
    assert "not known whether the action happened" in body["message"]
    assert "will not do it twice" in body["message"]
    assert len(outbox(tmp_path)) == 1  # it did happen, once


@pytest.mark.anyio
async def test_a_503_before_the_write_is_retried_and_creates_the_ticket(tmp_path):
    policy = Policy(True)
    _, registry = make(tmp_path, policy, faults="503:1")
    result, body = await run(registry)
    assert body["outcome"] == "created" and len(result.attempts) == 2
    assert len(outbox(tmp_path)) == 1 and len(policy.previews) == 1


@pytest.mark.anyio
async def test_the_agent_trace_counts_what_happened_not_what_the_model_was_told(tmp_path):
    tickets, registry = make(tmp_path, Policy(True), faults="lost")
    client = ScriptedClient([tool_turn(ticket_call()), text_turn("It is unknown.")])
    with registry:
        agent = await run_agent(
            QUESTION, client, registry, PROMPT, WIDE, PRICES, actions=tickets.actions
        )
    assert agent.trace["steps"][0]["tool_results"][0]["status"] == "unavailable"
    assert agent.trace["totals"]["actions"] == {"created": 1, "already_exists": 2}


# --- the confirmation and the tool timeout ---


@pytest.mark.anyio
async def test_a_slow_confirmation_runs_off_the_event_loop_with_no_timeout_and_writes_once(
    tmp_path,
):
    """S4-04: the confirmation waits in a thread of its own (not the event loop's, which keeps
    serving other requests, and not the timed worker), and the tool timeout does not cut it."""
    policy = Policy(True, wait_s=0.3)
    _, registry = make(tmp_path, policy, timeout_s=0.05, clock=time.monotonic)
    with registry:
        result, body = await run(registry)
    assert result.status == "ok" and body["outcome"] == "created"
    assert len(policy.threads) == 1
    assert policy.threads[0] != threading.current_thread().name
    assert not policy.threads[0].startswith("tool")  # not the registry's timed worker
    time.sleep(0.1)  # nothing left running that could write later
    assert len(outbox(tmp_path)) == 1


@pytest.mark.anyio
async def test_a_broken_outbox_is_a_tool_error_and_nothing_is_written(tmp_path):
    (tmp_path / "outbox.jsonl").write_text("not json\n", encoding="utf-8")
    policy = Policy(True)
    _, registry = make(tmp_path, policy)
    result, body = await run(registry)
    assert result.status == "tool_error" and "line 1 is not JSON" in body["message"]
    assert policy.previews == []
    assert (tmp_path / "outbox.jsonl").read_text(encoding="utf-8") == "not json\n"


# --- wiring ---


def test_the_agent_has_the_corpus_tools_and_the_ticket_tool():
    tickets = review_tickets_for(CONFIG, Policy(False), QUESTION)
    with agent_registry(CONFIG, None, tickets) as registry:  # handlers are not called
        assert list(registry.tools) == ["search_corpus", "read_chunk", "create_review_ticket"]
        tool = registry.tools["create_review_ticket"]
        assert tool.side_effect and tool.safe
        assert not registry.tools["search_corpus"].side_effect
        assert registry.versions()["create_review_ticket"]["version"] == "v1"


def test_the_outbox_and_the_trace_header_come_from_the_config():
    assert CONFIG.tools.create_review_ticket == "v1"
    assert CONFIG.tools.outbox.startswith("results/agent/")  # gitignored
    tickets = review_tickets_for(CONFIG, Policy(False), QUESTION)
    assert tickets.header() == {
        "request_id": request_id_for(QUESTION),
        "confirm_policy": "no",
        "outbox": CONFIG.tools.outbox,
    }
    assert request_id_for(f"  {QUESTION}\n") == request_id_for(QUESTION)


def test_a_partial_result_built_by_code_names_the_tickets_created():
    actions = [
        {"action": "declined", "ticket_id": "RT-a"},
        {"action": "created", "ticket_id": "RT-b"},
    ]
    text = partial_from_code("the step limit", [], actions)
    assert "Review tickets created: RT-b." in text and "RT-a" not in text


def test_the_lost_fault_parses_like_the_others():
    assert [f.describe() for f in parse_faults("lost:1,503")] == ["lost:1", "503"]


@pytest.mark.anyio
async def test_a_ticket_result_is_ours_and_not_wrapped_as_document_data(tmp_path):
    _, registry = make(tmp_path, Policy(True))
    result, _ = await run(registry)
    assert result.status == "ok" and not result.untrusted
    assert result.message()["content"] == result.content

"""Tool faults and retries (S3-05): the FAULTS flag, retries with backoff for safe tools only,
`unavailable` after the last retry, the response check for a changed format, and the agent not
calling an unavailable tool again. Toy tools, a fake sleep and clock; no index, no model calls."""

import json

import pytest
from agent_helpers import PROMPT, ScriptedClient, text_turn, tool_turn
from pydantic import BaseModel, ConfigDict

from factory_docs.agent import Limits, Prices, run_agent
from factory_docs.faults import Fault, change_format, parse_faults, with_faults
from factory_docs.models import ToolCall
from factory_docs.tools import ServiceUnavailable, Tool, ToolRegistry, load_tool_description

PRICES = Prices(0.10, 0.50)
WIDE = Limits(max_steps=10, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)


class LookupArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str


class Hit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_id: str
    pages: str | None  # required although it may be None: a missing field is not a None
    text: str


class Hits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hits: list[Hit]


HIT = {"doc_id": "D033", "pages": "3", "text": "Flammpunkt 23 °C"}


class Clock:
    """A fake clock that the fake sleep moves forward; records every wait."""

    def __init__(self):
        self.now = 0.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


class Service:
    """The toy service behind a tool: counts calls, returns HIT."""

    def __init__(self, result=None):
        self.calls = 0
        self.result = result

    def __call__(self, args: LookupArgs):
        self.calls += 1
        return self.result if self.result is not None else Hits(hits=[Hit(**HIT)])


@pytest.fixture
def describe(tmp_path):
    def describe(name: str):
        text = f"## description\nTool {name}.\n\n## arguments\n- query: What to look for.\n"
        (tmp_path / f"{name}_v1.md").write_text(text, encoding="utf-8")
        return load_tool_description(name, "v1", tmp_path)

    return describe


@pytest.fixture
def clock():
    return Clock()


def make_registry(describe, clock, faults="", safe=True, service=None, timeout_s=30.0):
    service = service or Service()
    tool = Tool("lookup", LookupArgs, service, describe("lookup"), Hits, safe=safe)
    tools = with_faults([tool], parse_faults(faults))
    registry = ToolRegistry(
        tools, timeout_s=timeout_s, max_retries=2, backoff_s=1.0, sleep=clock.sleep, clock=clock
    )
    return registry, service


def lookup(n: int = 1, query: str = "flash point") -> ToolCall:
    return ToolCall(id=f"c{n}", name="lookup", arguments=json.dumps({"query": query}))


def message_of(content: str) -> dict:
    data = json.loads(content)
    assert set(data) == {"error", "tool", "message"}
    return data


# --- the FAULTS flag ---


def test_faults_are_parsed_in_the_order_written():
    assert parse_faults("timeout, 429,503:1,schema") == [
        Fault("timeout"),
        Fault("429"),
        Fault("503", 1),
        Fault("schema"),
    ]
    assert parse_faults("") == [] and parse_faults(None) == []
    assert [f.describe() for f in parse_faults("503:2,schema")] == ["503:2", "schema"]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("500", "unknown fault '500'"),
        ("503:0", "positive whole number"),
        ("503:x", "positive whole number"),
    ],
)
def test_a_wrong_fault_is_an_error(text, error):
    with pytest.raises(ValueError, match=error):
        parse_faults(text)


def test_the_format_change_renames_doc_id_and_removes_text_at_any_depth():
    data = {"query": "q", "hits": [HIT, HIT], "chunks": [{"doc_id": "D1", "text": "t"}]}
    assert change_format(data) == {
        "query": "q",
        "hits": [{"document_id": "D033", "pages": "3"}] * 2,
        "chunks": [{"document_id": "D1"}],
    }


# --- 429, 503 and timeout: retries with backoff, then unavailable ---


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fault", "said"), [("503", "HTTP 503"), ("429", "HTTP 429"), ("timeout", "timeout")]
)
async def test_a_safe_tool_is_retried_with_backoff_then_unavailable(describe, clock, fault, said):
    registry, service = make_registry(describe, clock, fault)
    with registry:
        result = await registry.run(lookup())
    assert result.status == "unavailable"
    assert clock.waits == [1.0, 2.0]  # 3 attempts: max_retries 2, the wait doubles
    assert [a["error"] for a in result.attempts] == [result.attempts[0]["error"]] * 3
    assert said in result.attempts[0]["error"]
    assert service.calls == 0  # the fault answers instead of the service
    message = message_of(result.content)["message"]
    assert f"unavailable ({said}" in message and "3 attempts" in message
    assert "Do not call lookup again in this request" in message
    assert "do not answer from memory or guess" in message


@pytest.mark.anyio
async def test_a_fault_on_the_first_attempt_only_recovers_after_one_retry(describe, clock):
    registry, service = make_registry(describe, clock, "503:1")
    with registry:
        result = await registry.run(lookup())
        again = await registry.run(lookup(2))  # same arguments: counted already, not failed again
    assert result.status == "ok" and json.loads(result.content) == {"hits": [HIT]}
    assert result.attempts == [{"error": "HTTP 503", "wait_s": 1.0}, {"error": None}]
    assert clock.waits == [1.0]
    assert again.status == "ok" and again.attempts == [{"error": None}]
    assert service.calls == 2


@pytest.mark.anyio
async def test_a_retry_is_not_started_when_its_wait_does_not_fit_the_time_left(describe, clock):
    registry, _ = make_registry(describe, clock, "503", timeout_s=2.5)
    with registry:
        result = await registry.run(lookup())
    # The first wait (1 s) fits in 2.5 s; the second (2 s) does not fit in the 1.5 s left
    assert clock.waits == [1.0] and len(result.attempts) == 2
    assert result.status == "unavailable" and "2 attempts" in result.content


@pytest.mark.anyio
async def test_the_agent_request_time_left_limits_the_retries_too(describe, clock):
    registry, _ = make_registry(describe, clock, "503")
    with registry:
        result = await registry.run(lookup(), timeout_s=0.5)
    assert clock.waits == [] and len(result.attempts) == 1
    assert result.status == "unavailable"


@pytest.mark.anyio
async def test_a_tool_that_changes_something_is_never_retried(describe, clock):
    registry, _ = make_registry(describe, clock, "503", safe=False)
    with registry:
        result = await registry.run(lookup())
    assert result.status == "unavailable"
    assert clock.waits == [] and result.attempts == [{"error": "HTTP 503"}]
    message = message_of(result.content)["message"]
    assert "was not retried" in message and "may or may not have happened" in message


@pytest.mark.anyio
async def test_without_retries_configured_a_safe_tool_is_tried_once(describe, clock):
    tool = Tool("lookup", LookupArgs, Service(), describe("lookup"), Hits, safe=True)
    (tool,) = with_faults([tool], parse_faults("503"))
    with ToolRegistry([tool], timeout_s=5, sleep=clock.sleep, clock=clock) as registry:
        result = await registry.run(lookup())
    assert result.status == "unavailable" and len(result.attempts) == 1


@pytest.mark.anyio
async def test_a_handler_raising_service_unavailable_itself_is_retried(describe, clock):
    attempts = []

    def flaky(args):
        attempts.append(args.query)
        if len(attempts) < 3:
            raise ServiceUnavailable("503")
        return {"hits": [HIT]}

    registry, _ = make_registry(describe, clock, service=flaky)
    with registry:
        result = await registry.run(lookup())
    assert result.status == "ok" and len(attempts) == 3 and clock.waits == [1.0, 2.0]


# --- a changed format: the response check ---


@pytest.mark.anyio
async def test_a_changed_format_is_a_bad_response_with_the_errors_in_the_trace(describe, clock):
    registry, service = make_registry(describe, clock, "schema")
    with registry:
        result = await registry.run(lookup())
    assert service.calls == 1 and clock.waits == []  # the service answered; no retry
    assert result.status == "bad_response"
    data = message_of(result.content)
    assert data["error"] == "bad_response"
    assert "hits.0.doc_id: Field required" in data["message"]
    assert "hits.0.text: Field required" in data["message"]
    assert "hits.0.document_id: Extra inputs are not permitted" in data["message"]
    assert "Do not guess the missing values" in data["message"]
    assert "Flammpunkt" not in result.content and "D033" not in result.content  # no data
    assert "document_id" in result.detail and "D033" in result.detail  # the trace has it


@pytest.mark.anyio
async def test_a_dict_response_is_checked_without_any_fault(describe, clock):
    renamed = {"hits": [{"document_id": "D033", "pages": "3", "text": "x"}]}
    registry, _ = make_registry(describe, clock, service=Service(renamed))
    with registry:
        result = await registry.run(lookup())
    assert result.status == "bad_response" and "hits.0.doc_id: Field required" in result.content


@pytest.mark.anyio
async def test_a_removed_field_that_may_be_none_is_not_a_silent_none(describe, clock):
    no_pages = {"hits": [{"doc_id": "D033", "text": "x"}]}
    registry, _ = make_registry(describe, clock, service=Service(no_pages))
    with registry:
        result = await registry.run(lookup())
    assert result.status == "bad_response" and "hits.0.pages: Field required" in result.content


@pytest.mark.anyio
async def test_a_valid_dict_response_is_sent_as_the_checked_model(describe, clock):
    registry, _ = make_registry(describe, clock, service=Service({"hits": [HIT]}))
    with registry:
        result = await registry.run(lookup())
    assert result.status == "ok" and json.loads(result.content) == {"hits": [HIT]}


@pytest.mark.anyio
async def test_faults_act_in_the_order_written(describe, clock):
    registry, service = make_registry(describe, clock, "503:1,schema")
    with registry:
        result = await registry.run(lookup())
    assert result.attempts == [{"error": "HTTP 503", "wait_s": 1.0}, {"error": None}]
    assert result.status == "bad_response" and service.calls == 1


# --- the agent loop ---


@pytest.mark.anyio
async def test_the_agent_does_not_run_an_unavailable_tool_again_and_still_answers(describe, clock):
    registry, _ = make_registry(describe, clock, "503")
    client = ScriptedClient(
        [
            tool_turn(lookup(1)),
            tool_turn(lookup(2, "Flammpunkt"), lookup(3, "flash point D033")),
            text_turn("The document service is unavailable, so I cannot answer."),
        ]
    )
    with registry:
        run = await run_agent("Flash point of D033?", client, registry, PROMPT, WIDE, PRICES)
    assert run.stop_reason == "answered"
    assert run.answer == "The document service is unavailable, so I cannot answer."
    first, second = (s["tool_results"] for s in run.trace["steps"][:2])
    assert first[0]["status"] == "unavailable" and len(first[0]["attempts"]) == 3
    assert clock.waits == [1.0, 2.0]  # only the first call was tried
    for result in second:
        assert result["status"] == "unavailable" and result["attempts"] == []
        assert result["content"] == first[0]["content"]
        assert result["detail"] == "not run: the tool was unavailable earlier in this request"
    # The model saw the unavailable text for every call it made
    tool_messages = [m for m in client.seen[2] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == ["c1", "c2", "c3"]
    assert run.trace["tool_retries"] == {"max_retries": 2, "backoff_s": 1.0}


@pytest.mark.anyio
async def test_a_bad_response_does_not_block_the_tool(describe, clock):
    registry, service = make_registry(describe, clock, "schema")
    client = ScriptedClient([tool_turn(lookup(1)), tool_turn(lookup(2)), text_turn("No data.")])
    with registry:
        run = await run_agent("Flash point of D033?", client, registry, PROMPT, WIDE, PRICES)
    statuses = [s["tool_results"][0]["status"] for s in run.trace["steps"][:2]]
    assert statuses == ["bad_response", "bad_response"] and service.calls == 2

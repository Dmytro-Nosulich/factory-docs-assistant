"""One agent request with tickets, memory and the MCP server around the loop (S3-14), with a
scripted model and a fake server: no model call, no subprocess."""

import json

import pytest

import factory_docs.agent_request as agent_request
from factory_docs.agent import Limits
from factory_docs.agent_request import RequestOptions, ask_agent
from factory_docs.config import load_config
from factory_docs.models import ToolCall
from factory_docs.review_tickets import AlwaysNo, AlwaysYes
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn

CONFIG = load_config()
LIMITS = Limits.from_config(CONFIG)


class FakeConnection:
    """Stands in for McpConnection: lists no tools and records the groups it was started with."""

    started: list[list[str]] = []

    def __init__(self, config, groups):
        self.groups = list(groups)
        self.tools = []

    async def __aenter__(self):
        FakeConnection.started.append(self.groups)
        return self

    async def __aexit__(self, *exc):
        return None

    def info(self, used):
        return {"server": "fake", "version": "0", "start_s": 0.0, "tools_used": list(used)}


@pytest.fixture(autouse=True)
def no_mcp_tools(monkeypatch):
    monkeypatch.setattr(agent_request, "mcp_agent_tools", lambda connection, allowed: [])
    FakeConnection.started = []


def options(tmp_path, **fields) -> RequestOptions:
    base = {
        "limits": LIMITS,
        "confirm": AlwaysNo(),
        "memory_dir": tmp_path / "memory",
        "outbox": tmp_path / "outbox.jsonl",
        "traces_dir": tmp_path / "traces",
    }
    return RequestOptions(**(base | fields))


@pytest.mark.anyio
async def test_a_request_saves_its_trace_where_and_as_asked(tmp_path):
    client = ScriptedClient([text_turn("Hello, I answer from the SDS corpus.")])
    opts = options(tmp_path, trace_name="A05-1", groups=["public", "ehs"])
    result = await ask_agent("Hi!", CONFIG, client, None, opts, connect=FakeConnection)
    assert result.trace_path == tmp_path / "traces" / "A05-1.json"
    trace = json.loads(result.trace_path.read_text(encoding="utf-8"))
    assert trace["answer"] == "Hello, I answer from the SDS corpus."
    assert trace["caller_groups"] == ["public", "ehs"] == FakeConnection.started[0]
    assert trace["mcp"]["tools_allowed"] == CONFIG.agent.mcp_tools
    assert trace["confirm_policy"] == "no" and trace["memory"]["writes"] == []
    assert result.groups == ["public", "ehs"]


@pytest.mark.anyio
async def test_default_groups_come_from_the_config(tmp_path):
    client = ScriptedClient([text_turn("Hi.")])
    await ask_agent("Hi!", CONFIG, client, None, options(tmp_path), connect=FakeConnection)
    assert FakeConnection.started == [list(CONFIG.registry.caller_groups)]


@pytest.mark.anyio
async def test_the_ticket_goes_to_the_given_outbox_and_a_repeat_finds_it(tmp_path):
    args = json.dumps({"product_name": "RM 110", "reason": "check the flash point"})
    call = ToolCall("c1", "create_review_ticket", args)
    opts = options(tmp_path, confirm=AlwaysYes())
    for expected in ("created", "already_exists"):
        client = ScriptedClient([tool_turn(call), text_turn("Done.")])
        result = await ask_agent(
            "Open a ticket for RM 110.", CONFIG, client, None, opts, FakeConnection
        )
        assert [a["action"] for a in result.tickets.actions] == [expected]
    lines = (tmp_path / "outbox.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1


@pytest.mark.anyio
async def test_a_session_keeps_each_turn_and_sends_it_with_the_next(tmp_path):
    opts = options(tmp_path, session="A27")
    first = ScriptedClient([text_turn("Borvida acetone: -17 °C.")])
    await ask_agent(
        "What is the flash point of Borvida acetone?", CONFIG, first, None, opts, FakeConnection
    )
    second = ScriptedClient([text_turn("UN 1090.")])
    result = await ask_agent("And its UN number?", CONFIG, second, None, opts, FakeConnection)
    sent = [m["content"] for m in second.seen[0] if m["role"] in ("user", "assistant")]
    assert sent[:2] == ["What is the flash point of Borvida acetone?", "Borvida acetone: -17 °C."]
    session = json.loads((tmp_path / "memory" / "sessions" / "A27.json").read_text("utf-8"))
    assert [t["question"] for t in session["turns"]][-1] == "And its UN number?"
    assert session["turns"][-1]["trace"] == str(result.trace_path)  # outside the repo: absolute


@pytest.mark.anyio
async def test_a_bad_session_name_is_refused_before_any_call(tmp_path):
    client = ScriptedClient([])
    with pytest.raises(ValueError, match="session name"):
        await ask_agent(
            "Hi", CONFIG, client, None, options(tmp_path, session="../x"), FakeConnection
        )
    assert client.seen == []

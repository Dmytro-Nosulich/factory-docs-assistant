"""The stage 3 limits through the API (S4-07): a request may lower `[agent]` limits, never raise
them (422), and a limit it reaches gives a partial answer with its stop reason, as in stage 3.

No network: a scripted model, fakeredis and a fake MCP server (tests/test_service.py).
"""

import json

import pytest
from fastapi.testclient import TestClient

from factory_docs.models import ToolCall
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.test_service import (
    CONFIG,
    DEMO,
    assert_envelope,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
    trace_of,
)
from tests.test_service_stream import events_of, terminal

SEARCH = ToolCall("c1", "search_corpus", json.dumps({"query": "flash point acetone"}))
PARTIAL = "Partial: I did not finish the search; I did not check the flash point."


def limited_client() -> ScriptedClient:
    """A tool step, then (the step limit reached) the wrap-up answer."""
    return ScriptedClient([tool_turn(SEARCH), text_turn(PARTIAL)])


def test_a_lower_step_limit_gives_a_partial_answer_with_its_stop_reason(tmp_path):
    client = limited_client()
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask",
        json={"question": "Flash point of every acetone SDS?", "limits": {"max_steps": 2}},
        headers=DEMO,
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["partial"], body["stop_reason"]) == (True, "max_steps")
    assert body["answer"] == PARTIAL and body["model_calls"] == 2
    assert client.tool_choices == ["auto", "none"]  # the wrap-up call has tools off
    trace = trace_of(tmp_path, body["trace_id"])
    assert trace["limits"]["max_steps"] == 2
    assert trace["limits"]["max_tokens"] == CONFIG.agent.max_tokens  # the others: the server's


def test_a_lower_cost_limit_stops_before_the_first_call(tmp_path):
    client = ScriptedClient([text_turn(PARTIAL)])
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask", json={"question": "Hi", "limits": {"max_usd": 1e-9}}, headers=DEMO
    )
    assert response.status_code == 200
    assert (response.json()["partial"], response.json()["stop_reason"]) == (True, "max_usd")


def test_the_stream_carries_the_partial_answer_in_done(tmp_path):
    response = TestClient(build(tmp_path, limited_client())).post(
        "/v1/ask/stream",
        json={"question": "Flash point of every acetone SDS?", "limits": {"max_steps": 2}},
        headers=DEMO,
    )
    kind, done = terminal(events_of(response.text))
    assert kind == "done"
    assert (done["partial"], done["stop_reason"], done["answer"]) == (True, "max_steps", PARTIAL)


@pytest.mark.parametrize(
    "name, value",
    [
        ("max_steps", CONFIG.agent.max_steps + 1),
        ("max_tokens", CONFIG.agent.max_tokens + 1),
        ("max_usd", CONFIG.agent.max_usd * 2),
        ("request_timeout_s", CONFIG.agent.request_timeout_s + 1),
    ],
)
def test_a_limit_above_the_server_is_422(tmp_path, name, value):
    client = ScriptedClient([])
    response = TestClient(build(tmp_path, client)).post(
        "/v1/ask", json={"question": "Hi", "limits": {name: value}}, headers=DEMO
    )
    body = assert_envelope(response, 422, "invalid_request")
    (detail,) = body["error"]["details"]
    assert detail["loc"] == ["body", "limits", name]
    assert str(getattr(CONFIG.agent, name)) in detail["msg"]
    assert client.seen == []  # refused before the agent ran


@pytest.mark.parametrize(
    "limits",
    [{"max_steps": 1}, {"max_steps": 0}, {"max_tokens": 0}, {"max_usd": -1}, {"steps": 3}],
    ids=["one-step", "zero-steps", "zero-tokens", "negative-usd", "unknown-field"],
)
def test_an_invalid_limit_is_422(tmp_path, limits):
    response = TestClient(build(tmp_path, ScriptedClient([]))).post(
        "/v1/ask", json={"question": "Hi", "limits": limits}, headers=DEMO
    )
    assert_envelope(response, 422, "invalid_request")


def test_the_server_limits_are_accepted_as_they_are(tmp_path):
    limits = {
        "max_steps": CONFIG.agent.max_steps,
        "max_tokens": CONFIG.agent.max_tokens,
        "max_usd": CONFIG.agent.max_usd,
        "request_timeout_s": CONFIG.agent.request_timeout_s,
    }
    response = TestClient(build(tmp_path, ScriptedClient([text_turn("Hi.")]))).post(
        "/v1/ask", json={"question": "Hi", "limits": limits}, headers=DEMO
    )
    assert response.status_code == 200 and response.json()["partial"] is False

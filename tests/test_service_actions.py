"""Review tickets through the API (S4-07, decision 39): the `defer` policy and the confirm
endpoints. No ticket is written without a confirm, a second confirm is `already_exists`, and a
decision is final.

No network: a scripted model, fakeredis and a fake MCP server (tests/test_service.py).
"""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from factory_docs.models import ToolCall
from factory_docs.service.state import Keys
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.test_service import (
    CONFIG,
    DEMO,
    EHS,
    assert_envelope,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
    trace_of,
)

QUESTION = "Open a review ticket for RM 110: the label is damaged."
ARGS = {"product_name": "RM 110", "reason": "The label is damaged.", "priority": "high"}


def ticket_call(args: dict = ARGS, n: int = 1) -> ToolCall:
    return ToolCall(f"c{n}", "create_review_ticket", json.dumps(args))


def ticket_client(*calls: ToolCall) -> ScriptedClient:
    """Each request: one ticket tool call, then an answer."""
    turns = []
    for call in calls:
        turns += [tool_turn(call), text_turn("The ticket waits for your confirmation.")]
    return ScriptedClient(turns)


def outbox_lines(tmp_path) -> list[dict]:
    path = tmp_path / "service" / "outbox.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def defer_one(tmp_path, client=None):
    """An app and the action of one deferred ticket."""
    app = build(tmp_path, client or ticket_client(ticket_call()))
    http = TestClient(app)
    response = http.post("/v1/ask", json={"question": QUESTION}, headers=DEMO)
    assert response.status_code == 200
    (action,) = response.json()["pending_actions"]
    return app, http, response, action


def tool_result(client: ScriptedClient, call: int = 1) -> dict:
    """The ticket tool's JSON as the model saw it in its next call."""
    tool = next(m for m in client.seen[call] if m["role"] == "tool")
    return json.loads(tool["content"])


# no ticket without a confirm


def test_a_ticket_is_only_pending_after_the_request(tmp_path):
    client = ticket_client(ticket_call())
    app, http, response, action = defer_one(tmp_path, client)
    assert outbox_lines(tmp_path) == []
    assert action["product_name"] == "RM 110" and action["priority"] == "high"
    assert action["ticket_id"].startswith("RT-") and len(action["action_id"]) == 32
    result = tool_result(client)
    assert result["outcome"] == "pending_confirmation" and result["ticket_id"] is None
    assert "never say that a ticket was created" in result["message"]

    trace = trace_of(tmp_path, response.json()["trace_id"])
    assert trace["confirm_policy"] == "defer"
    assert trace["actions"] == [
        {
            "action": "deferred",
            "action_id": action["action_id"],
            "ticket_id": action["ticket_id"],
            "new": True,
        }
    ]
    status = http.get(f"/v1/actions/{action['action_id']}", headers=DEMO).json()
    assert status["status"] == "pending" and status["outcome"] is None


def test_the_service_describes_the_ticket_tool_with_v2_and_the_cli_keeps_v1(tmp_path):
    _, _, response, _ = defer_one(tmp_path)
    trace = trace_of(tmp_path, response.json()["trace_id"])
    assert trace["tools"]["create_review_ticket"]["version"] == "v2"
    assert CONFIG.tools.create_review_ticket == "v1"


def test_a_missing_reason_asks_the_user_and_stores_nothing(tmp_path):
    no_reason = ticket_call({"product_name": "RM 110"})
    client = ScriptedClient([tool_turn(no_reason), text_turn("Why should it be reviewed?")])
    app = build(tmp_path, client)
    response = TestClient(app).post("/v1/ask", json={"question": QUESTION}, headers=DEMO)
    assert response.json()["pending_actions"] == []
    assert asyncio.run(app.state.redis.keys("fd:demo:action:*")) == []


# confirm and reject


def test_confirm_writes_one_ticket_and_a_second_confirm_is_already_exists(tmp_path):
    _, http, _, action = defer_one(tmp_path)
    url = f"/v1/actions/{action['action_id']}/confirm"
    first = http.post(url, headers=DEMO)
    assert first.status_code == 200
    assert (first.json()["status"], first.json()["outcome"]) == ("created", "created")
    assert first.json()["expires_at"] is None and first.json()["decided_at"]
    second = http.post(url, headers=DEMO)
    assert second.status_code == 200
    assert (second.json()["status"], second.json()["outcome"]) == ("created", "already_exists")
    assert second.json()["ticket_id"] == first.json()["ticket_id"] == action["ticket_id"]

    (line,) = outbox_lines(tmp_path)
    assert line["ticket_id"] == action["ticket_id"]
    assert line["action_id"] == action["action_id"]
    assert line["confirmed_by"] == "api:demo"
    assert (line["product_name"], line["reason"]) == ("RM 110", "The label is damaged.")
    assert line["question"] == QUESTION


def test_parallel_confirms_write_one_ticket(tmp_path):
    app, _, _, action = defer_one(tmp_path)

    async def confirms():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            url = f"/v1/actions/{action['action_id']}/confirm"
            return await asyncio.gather(*(http.post(url, headers=DEMO) for _ in range(5)))

    responses = asyncio.run(confirms())
    assert [r.status_code for r in responses] == [200] * 5
    assert sorted(r.json()["outcome"] for r in responses) == ["already_exists"] * 4 + ["created"]
    assert len(outbox_lines(tmp_path)) == 1


def test_reject_writes_nothing_and_is_final(tmp_path):
    _, http, _, action = defer_one(tmp_path)
    base = f"/v1/actions/{action['action_id']}"
    rejected = http.post(f"{base}/reject", headers=DEMO)
    assert (rejected.json()["status"], rejected.json()["outcome"]) == ("rejected", "rejected")
    assert http.post(f"{base}/reject", headers=DEMO).json()["outcome"] == "rejected"
    assert_envelope(http.post(f"{base}/confirm", headers=DEMO), 409, "action_rejected")
    assert outbox_lines(tmp_path) == []


def test_a_confirmed_action_cannot_be_rejected(tmp_path):
    _, http, _, action = defer_one(tmp_path)
    base = f"/v1/actions/{action['action_id']}"
    http.post(f"{base}/confirm", headers=DEMO)
    assert_envelope(http.post(f"{base}/reject", headers=DEMO), 409, "action_confirmed")
    assert len(outbox_lines(tmp_path)) == 1


@pytest.mark.parametrize("action_id", ["0" * 32, "not-an-id", "A" * 32])
def test_an_unknown_action_is_404(tmp_path, action_id):
    http = TestClient(build(tmp_path))
    for method, url in [
        ("get", f"/v1/actions/{action_id}"),
        ("post", f"/v1/actions/{action_id}/confirm"),
        ("post", f"/v1/actions/{action_id}/reject"),
    ]:
        assert_envelope(getattr(http, method)(url, headers=DEMO), 404, "action_not_found")


def test_another_keys_action_is_404_and_untouched(tmp_path):
    _, http, _, action = defer_one(tmp_path)
    url = f"/v1/actions/{action['action_id']}/confirm"
    assert_envelope(http.post(url, headers=EHS), 404, "action_not_found")
    assert outbox_lines(tmp_path) == []
    assert http.post(url, headers=DEMO).json()["outcome"] == "created"


def test_an_expired_action_is_404(tmp_path):
    app, http, _, action = defer_one(tmp_path)
    asyncio.run(app.state.redis.delete(Keys("demo").action(action["action_id"])))  # = expired
    url = f"/v1/actions/{action['action_id']}/confirm"
    assert_envelope(http.post(url, headers=DEMO), 404, "action_not_found")


def test_a_pending_action_has_a_ttl_and_a_confirmed_one_has_none(tmp_path):
    app, http, _, action = defer_one(tmp_path)
    keys = Keys("demo")
    redis = app.state.redis
    ttl_s = app.state.services.config.api.action_ttl_hours * 3600
    assert 0 < asyncio.run(redis.ttl(keys.action(action["action_id"]))) <= ttl_s + 60
    http.post(f"/v1/actions/{action['action_id']}/confirm", headers=DEMO)
    assert asyncio.run(redis.ttl(keys.action(action["action_id"]))) == -1
    pointer = asyncio.run(redis.keys("fd:demo:ticket:*"))
    assert len(pointer) == 1 and asyncio.run(redis.ttl(pointer[0])) == -1


def test_confirm_needs_a_key(tmp_path):
    response = TestClient(build(tmp_path)).post(f"/v1/actions/{'0' * 32}/confirm")
    assert_envelope(response, 401, "unauthorized")


# the same ticket again


def test_the_same_question_again_reuses_the_pending_action(tmp_path):
    client = ticket_client(ticket_call(), ticket_call())
    app, http, _, action = defer_one(tmp_path, client)
    again = http.post("/v1/ask", json={"question": QUESTION}, headers=DEMO)
    (second,) = again.json()["pending_actions"]
    assert second["action_id"] == action["action_id"]
    assert tool_result(client, 3)["outcome"] == "pending_confirmation"
    trace = trace_of(tmp_path, again.json()["trace_id"])
    assert trace["actions"][0]["new"] is False
    assert len(asyncio.run(app.state.redis.keys("fd:demo:action:*"))) == 1


def test_after_a_confirm_the_same_question_is_already_exists(tmp_path):
    client = ticket_client(ticket_call(), ticket_call())
    _, http, _, action = defer_one(tmp_path, client)
    http.post(f"/v1/actions/{action['action_id']}/confirm", headers=DEMO)
    again = http.post("/v1/ask", json={"question": QUESTION}, headers=DEMO)
    assert again.json()["pending_actions"] == []
    result = tool_result(client, 3)
    assert (result["outcome"], result["ticket_id"]) == ("already_exists", action["ticket_id"])
    assert len(outbox_lines(tmp_path)) == 1


def test_after_a_reject_the_same_question_is_declined(tmp_path):
    client = ticket_client(ticket_call(), ticket_call())
    _, http, _, action = defer_one(tmp_path, client)
    http.post(f"/v1/actions/{action['action_id']}/reject", headers=DEMO)
    again = http.post("/v1/ask", json={"question": QUESTION}, headers=DEMO)
    assert again.json()["pending_actions"] == []
    assert tool_result(client, 3)["outcome"] == "declined"


def test_the_model_calling_twice_in_one_request_gives_one_action(tmp_path):
    client = ScriptedClient(
        [
            tool_turn(ticket_call(n=1), ticket_call(n=2)),
            text_turn("The ticket waits for your confirmation."),
        ]
    )
    app, _, response, _ = defer_one(tmp_path, client)
    assert len(response.json()["pending_actions"]) == 1
    assert len(asyncio.run(app.state.redis.keys("fd:demo:action:*"))) == 1


def test_two_keys_asking_the_same_question_get_separate_actions(tmp_path):
    client = ticket_client(ticket_call(), ticket_call())
    app, http, _, action = defer_one(tmp_path, client)
    other = http.post("/v1/ask", json={"question": QUESTION}, headers=EHS)
    (theirs,) = other.json()["pending_actions"]
    assert theirs["action_id"] != action["action_id"]
    assert theirs["ticket_id"] != action["ticket_id"]  # the key name is in the request ID

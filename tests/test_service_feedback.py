"""`POST /v1/feedback` (S4-07): the API form of `make feedback`. A rating of a session turn or a
trace of this API key; a down rating becomes a correction in the key's long-term memory (Redis),
and the next request shows it to the model. Every rating is logged to `[api] feedback_log`.

No network: a scripted model, fakeredis and a fake MCP server (tests/test_service.py).
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from factory_docs.feedback import correction_key
from factory_docs.service.state import Keys
from tests.agent_helpers import ScriptedClient, text_turn
from tests.test_service import (
    DEMO,
    EHS,
    assert_envelope,
    build,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
)

QUESTION = "What is the flash point of Borvida acetone?"
CORRECTION = "I need the document itself, with a quote."


def answered(tmp_path, session: str | None = "s1", answers: int = 2):
    """An app after one answered request (in a session, or not), and that response."""
    first = text_turn("The flash point is -17 °C.")
    client = ScriptedClient([first] + [text_turn("Again.")] * (answers - 1))
    app = build(tmp_path, client)
    http = TestClient(app)
    body = {"question": QUESTION} | ({"session_id": session} if session else {})
    response = http.post("/v1/ask", json=body, headers=DEMO)
    assert response.status_code == 200
    return app, http, client, response


def log_lines(tmp_path) -> list[dict]:
    path = tmp_path / "service" / "feedback.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def stored(app, caller: str = "demo") -> dict:
    raw = asyncio.run(app.state.redis.hgetall(Keys(caller).memory))
    return {k: json.loads(v) for k, v in raw.items()}


def test_a_down_rating_of_a_session_turn_is_a_correction_the_next_request_sees(tmp_path):
    app, http, client, _ = answered(tmp_path)
    response = http.post(
        "/v1/feedback",
        json={"session_id": "s1", "rating": "down", "correction": CORRECTION},
        headers=DEMO,
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["rating"], body["session_id"], body["turn"]) == ("down", "s1", 1)
    assert body["stored"]["action"] == "stored"
    assert body["stored"]["key"] == correction_key(QUESTION)

    (entry,) = stored(app).values()
    assert entry["kind"] == "correction" and entry["value"] == CORRECTION
    assert entry["source"]["via"] == "api:demo"
    assert entry["about"]["question"] == QUESTION
    (line,) = log_lines(tmp_path)
    assert line["rating"] == "down" and line["correction"] == CORRECTION

    http.post("/v1/ask", json={"question": QUESTION}, headers=DEMO)
    system = client.seen[1][0]["content"]
    assert CORRECTION in system and f'about "{QUESTION}"' in system
    assert stored(app, "ehs-demo") == {}


def test_a_down_rating_of_a_trace_works_without_a_session(tmp_path):
    app, http, _, answer = answered(tmp_path, session=None)
    response = http.post(
        "/v1/feedback",
        json={"trace_id": answer.json()["trace_id"], "rating": "down"},
        headers=DEMO,
    )
    assert response.status_code == 200
    assert response.json()["trace_id"] == answer.json()["trace_id"]
    (entry,) = stored(app).values()
    assert entry["value"] == ""  # rated wrong, no correction given


def test_an_up_rating_is_logged_only(tmp_path):
    app, http, _, _ = answered(tmp_path)
    response = http.post("/v1/feedback", json={"session_id": "s1", "rating": "up"}, headers=DEMO)
    assert response.status_code == 200 and response.json()["stored"] is None
    assert stored(app) == {}
    assert [line["rating"] for line in log_lines(tmp_path)] == ["up"]


def test_another_keys_trace_is_404(tmp_path):
    _, http, _, answer = answered(tmp_path, session=None)
    response = http.post(
        "/v1/feedback",
        json={"trace_id": answer.json()["trace_id"], "rating": "down"},
        headers=EHS,
    )
    assert_envelope(response, 404, "not_found")


def test_another_keys_session_is_404(tmp_path):
    _, http, _, _ = answered(tmp_path)
    response = http.post("/v1/feedback", json={"session_id": "s1", "rating": "up"}, headers=EHS)
    assert_envelope(response, 404, "not_found")


def test_an_unknown_turn_and_an_unknown_trace_are_404(tmp_path):
    _, http, _, _ = answered(tmp_path)
    turn = http.post(
        "/v1/feedback", json={"session_id": "s1", "turn": 5, "rating": "up"}, headers=DEMO
    )
    assert_envelope(turn, 404, "not_found")
    trace = http.post("/v1/feedback", json={"trace_id": "f" * 32, "rating": "up"}, headers=DEMO)
    assert_envelope(trace, 404, "not_found")


@pytest.mark.parametrize(
    "body",
    [
        {"rating": "down"},
        {"session_id": "s1", "trace_id": "f" * 32, "rating": "down"},
        {"trace_id": "../../config", "rating": "down"},
        {"trace_id": "f" * 32, "turn": 1, "rating": "down"},
        {"session_id": "s1", "rating": "sideways"},
        {"session_id": "s1", "rating": "down", "extra": 1},
    ],
    ids=["no-target", "two-targets", "path", "turn-without-session", "rating", "extra-field"],
)
def test_a_malformed_feedback_is_422(tmp_path, body):
    response = TestClient(build(tmp_path)).post("/v1/feedback", json=body, headers=DEMO)
    assert_envelope(response, 422, "invalid_request")


def test_a_correction_with_an_up_rating_is_invalid_feedback(tmp_path):
    _, http, _, _ = answered(tmp_path)
    response = http.post(
        "/v1/feedback",
        json={"session_id": "s1", "rating": "up", "correction": CORRECTION},
        headers=DEMO,
    )
    assert_envelope(response, 422, "invalid_feedback")


def test_feedback_needs_a_key(tmp_path):
    response = TestClient(build(tmp_path)).post(
        "/v1/feedback", json={"session_id": "s1", "rating": "up"}
    )
    assert_envelope(response, 401, "unauthorized")

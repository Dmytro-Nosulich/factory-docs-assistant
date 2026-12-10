"""Sessions and long-term memory through the API (S4-07): dialog turns in Redis, scoped by API
key, a lock per session, and remember_fact writes that parallel requests do not lose.

No network: a scripted model, fakeredis and a fake MCP server (tests/test_service.py). The
parallel tests drive the app through httpx's ASGI transport, so two requests really overlap on
one event loop, as two clients of one uvicorn process do.
"""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

import factory_docs.service.app as service_app
from factory_docs.memory import Entry
from factory_docs.models import ToolCall
from factory_docs.service.state import Keys, RedisMemory, SessionLock, entry_json
from tests.agent_helpers import ScriptedClient, text_turn, tool_turn
from tests.test_service import (
    DEMO,
    EHS,
    assert_envelope,
    build,
    fake_redis,
    no_mcp_tools,  # noqa: F401 - the autouse fixture applies here too
    trace_of,
)


def ask(http, question: str, session: str | None = "s1", headers=DEMO, **extra):
    body = {"question": question} | ({"session_id": session} if session is not None else {})
    body |= extra
    return http.post("/v1/ask", json=body, headers=headers)


async def stored_session(app, name: str, caller: str = "demo") -> dict | None:
    raw = await app.state.redis.get(Keys(caller).session(name))
    return json.loads(raw) if raw else None


def user_messages(messages: list[dict]) -> list[str]:
    return [m["content"] for m in messages if m["role"] == "user"]


# dialog turns


def test_a_second_turn_sees_the_first_and_both_are_stored(tmp_path):
    client = ScriptedClient(
        [text_turn("Borvida acetone: flash point -17 °C."), text_turn("Its UN number is 1090.")]
    )
    app = build(tmp_path, client)
    http = TestClient(app)
    first = ask(http, "What is the flash point of Borvida acetone?")
    second = ask(http, "And its UN number?")
    assert (first.status_code, second.status_code) == (200, 200)
    assert (first.json()["session_id"], first.json()["turn"]) == ("s1", 1)
    assert (second.json()["session_id"], second.json()["turn"]) == ("s1", 2)
    history = user_messages(client.seen[1])
    assert "What is the flash point of Borvida acetone?" in history[0]
    assert history[-1].endswith("And its UN number?")
    assert "Borvida acetone: flash point -17 °C." in [
        m["content"] for m in client.seen[1] if m["role"] == "assistant"
    ]

    session = asyncio.run(stored_session(app, "s1"))
    assert [t["question"] for t in session["turns"]] == [
        "What is the flash point of Borvida acetone?",
        "And its UN number?",
    ]
    trace = trace_of(tmp_path, second.json()["trace_id"])
    assert trace["memory"]["session"]["path"] == "redis:fd:demo:session:s1"
    assert trace["memory"]["dir"] == "redis:fd:demo"


def test_a_request_without_a_session_has_no_turn(tmp_path):
    response = ask(TestClient(build(tmp_path, ScriptedClient([text_turn("Hi.")]))), "Hi", None)
    assert response.status_code == 200
    assert (response.json()["session_id"], response.json()["turn"]) == (None, None)


def test_sessions_are_scoped_to_the_api_key(tmp_path):
    client = ScriptedClient([text_turn("One."), text_turn("Two.")])
    app = build(tmp_path, client)
    http = TestClient(app)
    ask(http, "First question of demo", headers=DEMO)
    second = ask(http, "First question of ehs-demo", headers=EHS)
    assert second.json()["turn"] == 1
    assert user_messages(client.seen[1]) == [user_messages(client.seen[1])[-1]]
    assert len(asyncio.run(stored_session(app, "s1", "demo"))["turns"]) == 1
    assert len(asyncio.run(stored_session(app, "s1", "ehs-demo"))["turns"]) == 1


@pytest.mark.parametrize("session", ["", "-starts-with-dash", "has space", "x" * 65, "../etc"])
def test_a_bad_session_id_is_422(tmp_path, session):
    response = ask(TestClient(build(tmp_path, ScriptedClient([]))), "Hi", session)
    body = assert_envelope(response, 422, "invalid_request")
    assert body["error"]["details"][0]["loc"] == ["body", "session_id"]


# the lock


def parallel(app, *bodies: dict) -> list[httpx.Response]:
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            calls = [http.post("/v1/ask", json=b, headers=DEMO) for b in bodies]
            return await asyncio.gather(*calls)

    return asyncio.run(run())


def slow_app(tmp_path, delay_s: float = 0.2):
    """Every model call takes delay_s, so two requests overlap."""
    return build(tmp_path, ScriptedClient([], forever=text_turn("Noted."), delay_s=delay_s))


def test_two_parallel_requests_in_one_session_keep_both_turns(tmp_path):
    app = slow_app(tmp_path)
    responses = parallel(
        app,
        {"question": "First parallel question", "session_id": "s1"},
        {"question": "Second parallel question", "session_id": "s1"},
    )
    assert [r.status_code for r in responses] == [200, 200]
    assert sorted(r.json()["turn"] for r in responses) == [1, 2]
    session = asyncio.run(stored_session(app, "s1"))
    assert sorted(t["question"] for t in session["turns"]) == [
        "First parallel question",
        "Second parallel question",
    ]


def test_without_the_lock_a_parallel_turn_is_lost(tmp_path, monkeypatch):
    """The control for the test above: the same requests with the lock switched off."""
    monkeypatch.setattr(service_app, "session_lock", lambda *args: None)
    app = slow_app(tmp_path)
    responses = parallel(
        app,
        {"question": "First parallel question", "session_id": "s1"},
        {"question": "Second parallel question", "session_id": "s1"},
    )
    assert [r.status_code for r in responses] == [200, 200]
    assert len(asyncio.run(stored_session(app, "s1"))["turns"]) == 1


def test_parallel_requests_in_different_sessions_do_not_wait(tmp_path):
    app = slow_app(tmp_path, delay_s=0.3)

    async def timed():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            loop = asyncio.get_running_loop()
            start = loop.time()
            await asyncio.gather(
                *(
                    http.post("/v1/ask", json={"question": "Hi", "session_id": s}, headers=DEMO)
                    for s in ("a", "b")
                )
            )
            return loop.time() - start

    assert asyncio.run(timed()) < 0.55  # one call is 0.3 s; one after the other would be 0.6 s


def test_a_busy_session_is_409_after_the_wait(tmp_path):
    app = build(tmp_path, ScriptedClient([]), session_wait_s=0.1)
    asyncio.run(app.state.redis.set(Keys("demo").lock("s1"), "someone-else", px=60_000))
    response = ask(TestClient(app), "Hi")
    assert_envelope(response, 409, "session_busy")
    assert response.headers["Retry-After"] == str(app.state.services.config.api.retry_after_s)


def test_a_busy_session_is_409_on_the_stream_before_the_200(tmp_path):
    app = build(tmp_path, ScriptedClient([]), session_wait_s=0.1)
    asyncio.run(app.state.redis.set(Keys("demo").lock("s1"), "someone-else", px=60_000))
    response = TestClient(app).post(
        "/v1/ask/stream", json={"question": "Hi", "session_id": "s1"}, headers=DEMO
    )
    assert_envelope(response, 409, "session_busy")


def test_the_lock_is_released_after_a_request_and_after_a_stream(tmp_path):
    app = build(tmp_path, ScriptedClient([], forever=text_turn("Hi.")))
    http = TestClient(app)
    assert ask(http, "Hi").status_code == 200
    stream = http.post("/v1/ask/stream", json={"question": "Hi", "session_id": "s1"}, headers=DEMO)
    assert "event: done" in stream.text
    assert asyncio.run(app.state.redis.exists(Keys("demo").lock("s1"))) == 0
    assert len(asyncio.run(stored_session(app, "s1"))["turns"]) == 2


@pytest.mark.anyio
async def test_the_lock_releases_only_its_own_token():
    redis = fake_redis()
    mine = SessionLock(redis, "lock", ttl_s=60, wait_s=0, retry_after_s=1)
    await mine.acquire()
    await redis.set("lock", "another-request")  # ours expired and another request took it
    await mine.release()
    assert await redis.get("lock") == "another-request"
    await mine.release()  # a second release does nothing


# long-term memory


def remember(key: str, value: str, n: int = 1) -> ToolCall:
    return ToolCall(f"m{n}", "remember_fact", json.dumps({"key": key, "value": value}))


async def memory_hash(app, caller: str = "demo") -> dict:
    raw = await app.state.redis.hgetall(Keys(caller).memory)
    return {k: json.loads(v)["value"] for k, v in raw.items()}


def test_remember_fact_writes_to_redis_and_the_next_request_sees_it(tmp_path):
    client = ScriptedClient(
        [
            tool_turn(remember("answer_language", "German")),
            text_turn("Noted: German."),
            text_turn("Hallo."),
        ]
    )
    app = build(tmp_path, client)
    http = TestClient(app)
    assert ask(http, "Please always answer me in German", None).status_code == 200
    assert asyncio.run(memory_hash(app)) == {"answer_language": "German"}
    ask(http, "Hello", None)
    system = client.seen[2][0]["content"]
    assert "- answer_language: German" in system
    assert asyncio.run(memory_hash(app, "ehs-demo")) == {}


class FactPerQuestion:
    """A slow model whose first step remembers the fact its question names (role or site),
    then answers; the reply depends on the request, not on the order of the calls."""

    async def chat_with_tools(self, messages, tools, tool_choice="auto", *, stream=False, **kw):
        await asyncio.sleep(0.1)
        if any(m["role"] == "tool" for m in messages):
            return text_turn("Noted.")
        question = user_messages(messages)[-1]
        if "my role" in question:
            return tool_turn(remember("role", "chemist", 1))
        return tool_turn(remember("site", "Kyiv", 2))


def test_parallel_requests_of_one_key_keep_each_others_facts(tmp_path):
    app = build(tmp_path, FactPerQuestion())
    responses = parallel(
        app,
        {"question": "I am a chemist at the site in Kyiv, remember my role"},
        {"question": "I am a chemist at the site in Kyiv, remember my site"},
    )
    assert [r.status_code for r in responses] == [200, 200]
    assert asyncio.run(memory_hash(app)) == {"role": "chemist", "site": "Kyiv"}


OLD_FACT = Entry(
    "role", "welder", "fact", {}, "2020-01-01T00:00:00+00:00", "2020-04-01T00:00:00+00:00"
)


def test_an_expired_fact_is_dropped_from_redis_and_listed_in_the_trace(tmp_path):
    app = build(tmp_path, ScriptedClient([], forever=text_turn("Hi.")))
    asyncio.run(app.state.redis.hset(Keys("demo").memory, "role", entry_json(OLD_FACT)))
    response = ask(TestClient(app), "Hi", None)
    trace = trace_of(tmp_path, response.json()["trace_id"])
    assert [e["value"] for e in trace["memory"]["long_term"]["expired_dropped"]] == ["welder"]
    assert trace["memory"]["long_term"]["path"] == "redis:fd:demo:mem"
    assert asyncio.run(memory_hash(app)) == {}


@pytest.mark.anyio
async def test_dropping_an_expired_fact_keeps_a_rewrite_made_meanwhile():
    redis = fake_redis()
    keys = Keys("demo")
    await redis.hset(keys.memory, "role", entry_json(OLD_FACT))
    memory = RedisMemory(redis, keys, 3600)
    store = await memory.load_store()  # drops the expired entry from its snapshot
    assert store.entries == [] and [e.value for e in store.dropped] == ["welder"]
    fresh = replace(OLD_FACT, value="chemist", expires_at="2999-01-01T00:00:00+00:00")
    await redis.hset(keys.memory, "role", entry_json(fresh))  # another request, meanwhile
    await memory.save_store(store)
    assert json.loads(await redis.hget(keys.memory, "role"))["value"] == "chemist"

"""The model fallback (S4-15, decision 40): `FallbackClient` and `Breaker`, alone and inside the
agent loop. Scripted model turns and a toy tool; no index and no model calls."""

import pytest
from agent_helpers import PROMPT, ScriptedClient, ScriptedSummaries, text_turn, tool_turn

from factory_docs.agent import Limits, Prices, run_agent
from factory_docs.fallback import (
    Breaker,
    FallbackClient,
    FallbackSetup,
    fallback_used,
    transient_failure,
)
from factory_docs.models import ModelCallError, ToolCall
from factory_docs.tools import ToolRegistry
from tests.test_agent_async import describe, search_tool  # noqa: F401 (describe is a fixture)

pytestmark = pytest.mark.anyio

PRIMARY = Prices(0.10, 0.50)
FALLBACK = Prices(1.00, 5.00)  # dearer on purpose, so a test can see which prices are used
WIDE = Limits(max_steps=10, max_tokens=1_000_000, max_usd=1.0, request_timeout_s=600)


def down(status: int | None = 503) -> ModelCallError:
    """A primary failure that outlasted its retries (transient)."""
    return ModelCallError(f"HTTP {status} (gave up after 4 attempts)", status, 4, transient=True)


def refused(status: int | None = 400) -> ModelCallError:
    return ModelCallError(f"HTTP {status}", status, 1, transient=False)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def wrap(primary, fallback=None, breaker=None) -> FallbackClient:
    setup = FallbackSetup(
        client=fallback,
        model_key="fallback-model" if fallback is not None else None,
        slug="vendor/fallback" if fallback is not None else None,
        prices=FALLBACK if fallback is not None else None,
        breaker=breaker,
        label="trace-1",
    )
    return FallbackClient(primary, "primary-model", PRIMARY, setup)


# the switch


@pytest.mark.parametrize("error", [down(503), down(429), down(None), down(502)])
async def test_a_transient_primary_failure_repeats_the_call_on_the_fallback(error):
    primary = ScriptedClient([error])
    fallback = ScriptedClient([text_turn("From the fallback.")])
    client = wrap(primary, fallback)
    turn = await client.chat_with_tools([{"role": "user", "content": "Q"}], [])
    assert turn.response.content == "From the fallback."
    assert fallback.seen == primary.seen  # the same call, unchanged
    record = client.record()
    assert record["used"] is True and record["from_call"] == 1
    assert record["reason"] == "primary_failed" and record["model_key"] == "fallback-model"
    assert record["errors"][0]["status"] == error.status
    assert record["errors"][0]["transient"] is True


@pytest.mark.parametrize("error", [refused(400), refused(402), refused(None)])
async def test_a_failure_the_fallback_would_share_is_raised_unchanged(error):
    """400 (the request), 402 (credit on the same key), a malformed reply: no switch."""
    fallback = ScriptedClient([])
    client = wrap(ScriptedClient([error]), fallback)
    with pytest.raises(ModelCallError) as e:
        await client.chat_with_tools([], [])
    assert e.value is error and fallback.seen == []
    assert client.record()["used"] is False and client.record()["errors"][0]["transient"] is False


async def test_once_switched_the_rest_of_the_request_stays_on_the_fallback():
    primary = ScriptedClient([text_turn("one"), down(), text_turn("never")])
    fallback = ScriptedClient([text_turn("two"), text_turn("three")])
    client = wrap(primary, fallback)
    answers = [(await client.chat_with_tools([], [])).response.content for _ in range(3)]
    assert answers == ["one", "two", "three"]
    assert len(primary.seen) == 2 and len(fallback.seen) == 2
    assert client.record()["from_call"] == 2


async def test_a_failing_fallback_raises_and_both_errors_are_recorded():
    client = wrap(ScriptedClient([down(503)]), ScriptedClient([down(None)]))
    with pytest.raises(ModelCallError):
        await client.chat_with_tools([], [])
    errors = client.record()["errors"]
    assert [(e["model_key"], e["status"]) for e in errors] == [
        ("primary-model", 503),
        ("fallback-model", None),
    ]
    assert transient_failure({"fallback": client.record()}) is True


async def test_with_no_fallback_configured_the_error_is_raised_and_recorded():
    client = wrap(ScriptedClient([down(503)]))
    with pytest.raises(ModelCallError):
        await client.chat_with_tools([], [])
    record = client.record()
    assert record["configured"] is False and record["used"] is False
    assert transient_failure({"fallback": record}) is True


async def test_the_summary_call_falls_back_too():
    primary = ScriptedSummaries([down(503)])
    fallback = ScriptedSummaries(['{"summary": "s"}'])
    client = wrap(primary, fallback)
    reply = await client.complete([{"role": "user", "content": "x"}], {}, "memory_summary")
    assert reply.content == '{"summary": "s"}' and fallback.calls[0]["schema_name"] == (
        "memory_summary"
    )


async def test_the_prices_follow_the_model_that_answers():
    client = wrap(ScriptedClient([down()]), ScriptedClient([text_turn("x")]))
    assert client.prices.usd(1_000_000, 0) == pytest.approx(0.10)
    await client.chat_with_tools([], [])
    assert client.prices.usd(1_000_000, 0) == pytest.approx(1.00)


# the breaker


async def test_after_a_primary_failure_the_breaker_skips_the_primary_until_the_cooldown_ends():
    clock = Clock()
    breaker = Breaker(cooldown_s=30, clock=clock)
    first = wrap(ScriptedClient([down()]), ScriptedClient([text_turn("a")]), breaker)
    await first.chat_with_tools([], [])
    assert breaker.is_open()

    clock.now += 10  # a second request inside the cooldown: the primary is not called
    primary = ScriptedClient([])
    second = wrap(primary, ScriptedClient([text_turn("b")]), breaker)
    assert (await second.chat_with_tools([], [])).response.content == "b"
    assert primary.seen == [] and second.record()["reason"] == "breaker_open"
    assert second.record()["errors"] == []

    clock.now += 25  # after the cooldown the primary is tried again
    primary = ScriptedClient([text_turn("c")])
    third = wrap(primary, ScriptedClient([]), breaker)
    assert (await third.chat_with_tools([], [])).response.content == "c"
    assert len(primary.seen) == 1 and third.record()["used"] is False


async def test_a_refused_request_does_not_trip_the_breaker():
    breaker = Breaker(cooldown_s=30, clock=Clock())
    with pytest.raises(ModelCallError):
        await wrap(ScriptedClient([refused(400)]), ScriptedClient([]), breaker).chat_with_tools(
            [], []
        )
    assert not breaker.is_open()


async def test_without_a_fallback_the_breaker_never_skips_the_primary():
    breaker = Breaker(cooldown_s=30, clock=Clock())
    breaker.trip()
    primary = ScriptedClient([text_turn("still tried")])
    turn = await wrap(primary, None, breaker).chat_with_tools([], [])
    assert turn.response.content == "still tried"


# inside the agent loop


async def test_a_run_that_loses_the_primary_mid_request_is_finished_by_the_fallback(describe):  # noqa: F811
    call = ToolCall(id="c1", name="search", arguments='{"query": "flash point"}')
    primary = ScriptedClient([tool_turn(call, cost_usd=0.001), down(503)])
    fallback = ScriptedClient([text_turn("The flash point is -17 °C.", cost_usd=0.002)])
    client = wrap(primary, fallback)
    with ToolRegistry([search_tool(describe, safe=True)], timeout_s=5) as registry:
        run = await run_agent("Q?", client, registry, PROMPT, WIDE, client.prices)
    run.trace["fallback"] = client.record()
    assert run.stop_reason == "answered" and run.answer == "The flash point is -17 °C."
    assert run.model_calls == 2 and run.cost_usd == pytest.approx(0.003)
    # the fallback got the whole history: the question, the tool call and its result
    roles = [m["role"] for m in fallback.seen[0]]
    assert roles[-2:] == ["assistant", "tool"]
    assert fallback_used(run.trace) and run.trace["fallback"]["from_call"] == 2


async def test_a_run_with_both_models_down_ends_with_model_error(describe):  # noqa: F811
    client = wrap(ScriptedClient([down(503)]), ScriptedClient([down(429)]))
    with ToolRegistry([search_tool(describe, safe=True)], timeout_s=5) as registry:
        run = await run_agent("Q?", client, registry, PROMPT, WIDE, client.prices)
    assert run.stop_reason == "model_error" and run.partial is True
    assert transient_failure({"fallback": client.record()})

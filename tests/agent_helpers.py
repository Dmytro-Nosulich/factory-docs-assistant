"""Test helpers for the agent loop: scripted model turns and a scripted client, no model calls.
Shared by test_tools.py and test_agent.py."""

import asyncio

from factory_docs.models import ModelCallError, ModelResponse, ToolCall, ToolTurn
from factory_docs.prompts import Prompt

PROMPT = Prompt(
    name="agent",
    version="test",
    system="You are a test agent.",
    user="{{question}}",
    sha256="0" * 12,
)


def response(
    content: str | None,
    finish: str,
    prompt_tokens: int | None = 10,
    completion_tokens: int | None = 5,
    cost_usd: float | None = 0.0,
) -> ModelResponse:
    return ModelResponse(
        content=content,
        finish_reason=finish,
        response_model="fake",
        provider="fake",
        generation_id=None,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        reasoning_tokens=None,
        cost_usd=cost_usd,
        latency_s=0.0,
        total_s=0.0,
        attempts=1,
    )


def tool_turn(*calls: ToolCall, **usage) -> ToolTurn:
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
            for c in calls
        ],
    }
    return ToolTurn(response("", "tool_calls", **usage), tuple(calls), message)


def text_turn(text: str, **usage) -> ToolTurn:
    return ToolTurn(response(text, "stop", **usage), (), {"role": "assistant", "content": text})


class ScriptedClient:
    """An async tool-calling client (S4-04) that replays turns (a ModelCallError in the list is
    raised) and records the history, tool_choice and stream flag of each call. `forever` is
    returned once the list is used up. delay_s: each call waits that long first (a slow model).
    A streamed call sends the reply's text to on_token in pieces of `piece` characters."""

    def __init__(self, turns: list, forever=None, delay_s: float = 0.0, piece: int = 4):
        self.turns = list(turns)
        self.forever = forever
        self.delay_s = delay_s
        self.piece = piece
        self.seen: list[list[dict]] = []
        self.tool_choices: list = []
        self.streams: list[bool] = []

    async def chat_with_tools(
        self, messages, tools, tool_choice="auto", *, stream=False, on_token=None
    ) -> ToolTurn:
        self.seen.append([dict(m) for m in messages])
        self.tool_choices.append(tool_choice)
        self.streams.append(stream)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        turn = self.turns.pop(0) if self.turns else self.forever
        if turn is None:
            raise AssertionError("the scripted client ran out of turns")
        if callable(turn):
            turn = turn(len(self.seen))
        if isinstance(turn, ModelCallError):
            raise turn
        text = turn.response.content or ""
        if stream and on_token is not None:
            for start in range(0, len(text), self.piece):
                await on_token(text[start : start + self.piece])
        return turn


class ScriptedSummaries:
    """An async ChatClient (S4-04) for the memory summary call (S3-11): replays replies (a str
    is the reply text, a ModelCallError is raised) and records each call's messages and schema
    name."""

    def __init__(self, replies: list, **usage):
        self.replies = list(replies)
        self.usage = usage
        self.calls: list[dict] = []

    async def complete(self, messages, schema, schema_name="extraction"):
        self.calls.append({"messages": messages, "schema": schema, "schema_name": schema_name})
        if not self.replies:
            raise AssertionError("no summary call was expected")
        reply = self.replies.pop(0)
        if isinstance(reply, ModelCallError):
            raise reply
        return response(reply, "stop", **self.usage)

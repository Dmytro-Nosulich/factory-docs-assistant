"""Test helpers for the agent loop: scripted model turns and a scripted client, no model calls.
Shared by test_tools.py and test_agent.py."""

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
    """A ToolChatClient that replays turns (a ModelCallError in the list is raised) and records
    the history and tool_choice of each call. `forever` is returned once the list is used up."""

    def __init__(self, turns: list, forever=None):
        self.turns = list(turns)
        self.forever = forever
        self.seen: list[list[dict]] = []
        self.tool_choices: list = []

    def chat_with_tools(self, messages, tools, tool_choice="auto") -> ToolTurn:
        self.seen.append([dict(m) for m in messages])
        self.tool_choices.append(tool_choice)
        turn = self.turns.pop(0) if self.turns else self.forever
        if turn is None:
            raise AssertionError("the scripted client ran out of turns")
        if callable(turn):
            turn = turn(len(self.seen))
        if isinstance(turn, ModelCallError):
            raise turn
        return turn


class ScriptedSummaries:
    """A ChatClient for the memory summary call (S3-11): replays replies (a str is the reply
    text, a ModelCallError is raised) and records each call's messages and schema name."""

    def __init__(self, replies: list, **usage):
        self.replies = list(replies)
        self.usage = usage
        self.calls: list[dict] = []

    def complete(self, messages, schema, schema_name="extraction"):
        self.calls.append({"messages": messages, "schema": schema, "schema_name": schema_name})
        if not self.replies:
            raise AssertionError("no summary call was expected")
        reply = self.replies.pop(0)
        if isinstance(reply, ModelCallError):
            raise reply
        return response(reply, "stop", **self.usage)

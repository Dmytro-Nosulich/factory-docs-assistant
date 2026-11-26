"""The tool registry (S3-03): description files, specs, and every failure reaching the model as
text. Toy tools with description files in tmp_path; no index and no model calls."""

import json
import threading

import pytest
from pydantic import BaseModel, ConfigDict, Field

from factory_docs.models import ModelResponse, ToolCall, ToolTurn
from factory_docs.tools import Tool, ToolFailed, ToolRegistry, load_tool_description

DESCRIPTIONS = {
    "echo": """<!-- header, not sent -->
## description
Repeat a short text.

## arguments
- text: The text to repeat,
  at most 20 characters.
- times: How often.
""",
    "boom": "## description\nAlways fails.\n\n## arguments\n- text: Anything.\n",
    "slow": "## description\nTakes long.\n\n## arguments\n- text: Anything.\n",
}


class EchoArgs(BaseModel):
    """A docstring for us, not for the model."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=20)
    times: int = Field(default=1, ge=1, le=3)


class TextArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str


class Echo(BaseModel):
    text: str


@pytest.fixture
def tools_dir(tmp_path):
    for name, text in DESCRIPTIONS.items():
        (tmp_path / f"{name}_v1.md").write_text(text, encoding="utf-8")
    return tmp_path


@pytest.fixture
def release():
    """Lets a blocked slow tool finish, so no test leaves a thread waiting."""
    event = threading.Event()
    yield event
    event.set()


@pytest.fixture
def registry(tools_dir, release):
    def echo(args: EchoArgs) -> Echo:
        return Echo(text=args.text * args.times)

    def boom(args: TextArgs) -> Echo:
        raise RuntimeError("database is locked")

    def slow(args: TextArgs) -> Echo:
        release.wait(5)
        return Echo(text="late")

    handlers = {"echo": (EchoArgs, echo), "boom": (TextArgs, boom), "slow": (TextArgs, slow)}
    tools = [
        Tool(name, model, handler, load_tool_description(name, "v1", tools_dir))
        for name, (model, handler) in handlers.items()
    ]
    registry = ToolRegistry(tools, timeout_s=0.2)
    yield registry
    registry.close()


def call(name: str, arguments: str, call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def error_of(content: str) -> dict:
    data = json.loads(content)
    assert set(data) == {"error", "tool", "message"}
    return data


# --- description files ---


def test_description_file_is_split_into_description_and_arguments(tools_dir):
    d = load_tool_description("echo", "v1", tools_dir)
    assert d.description == "Repeat a short text."
    assert d.arguments == {
        "text": "The text to repeat, at most 20 characters.",
        "times": "How often.",
    }
    assert len(d.sha256) == 12 and "header" not in d.description


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("## arguments\n- text: x\n", "expected '## description', then '## arguments'"),
        ("## description\nx\n", "expected '## description', then '## arguments'"),
        ("## description\nx\n## arguments\ntext: x\n", "expected '- name: text'"),
        ("## description\nx\n## arguments\n- text: a\n- text: b\n", "described twice"),
    ],
)
def test_malformed_description_files_are_rejected(tmp_path, text, error):
    (tmp_path / "bad_v1.md").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        load_tool_description("bad", "v1", tmp_path)


def test_missing_version_lists_the_available_ones(tools_dir):
    with pytest.raises(FileNotFoundError, match=r"echo_v9.md; available versions: \['v1'\]"):
        load_tool_description("echo", "v9", tools_dir)


def test_every_argument_needs_exactly_one_description_line(tools_dir):
    description = load_tool_description("boom", "v1", tools_dir)  # describes `text` only
    with pytest.raises(ValueError, match=r"\['text', 'times'\] in the model, \['text'\]"):
        Tool("boom", EchoArgs, lambda a: Echo(text=""), description)


def test_a_tool_must_forbid_unknown_arguments_and_match_its_description(tools_dir):
    class Loose(BaseModel):
        text: str

    description = load_tool_description("boom", "v1", tools_dir)
    with pytest.raises(ValueError, match="must forbid extra fields"):
        Tool("boom", Loose, lambda a: Echo(text=""), description)
    with pytest.raises(ValueError, match="has the description of 'boom'"):
        Tool("slow", TextArgs, lambda a: Echo(text=""), description)


# --- specs ---


def test_spec_is_openai_format_with_the_file_wording_only(registry):
    spec = registry.specs()[0]
    assert spec["type"] == "function"
    function = spec["function"]
    assert function["name"] == "echo"
    assert function["description"] == "Repeat a short text."
    parameters = function["parameters"]
    assert parameters["additionalProperties"] is False
    assert parameters["required"] == ["text"]
    assert parameters["properties"]["text"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 20,
        "description": "The text to repeat, at most 20 characters.",
    }
    text = json.dumps(spec)
    assert "title" not in text and "docstring" not in text  # Pydantic's extras are dropped


def test_versions_name_the_description_files(registry, tools_dir):
    sha = load_tool_description("echo", "v1", tools_dir).sha256
    assert registry.versions()["echo"] == {"version": "v1", "sha256": sha}


def test_duplicate_tool_names_are_rejected(registry):
    echo = registry.tools["echo"]
    with pytest.raises(ValueError, match="duplicate tool names"):
        ToolRegistry([echo, echo], timeout_s=1)


# --- running a call: every outcome is text, nothing raises ---


def test_a_valid_call_returns_the_response_model_as_json(registry):
    result = registry.run(call("echo", '{"text": "ab", "times": 2}'))
    assert result.status == "ok"
    assert json.loads(result.content) == {"text": "abab"}
    assert result.message() == {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": '{"text":"abab"}',
    }
    assert result.detail is None and result.duration_s >= 0


def test_an_unknown_tool_names_the_tools_there_are(registry):
    result = registry.run(call("delete_all", "{}"))
    assert result.status == "unknown_tool"
    assert "the tools are: echo, boom, slow" in error_of(result.content)["message"]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ('{"text": "ab"', "not valid JSON"),
        ('["ab"]', "must be one JSON object"),
        ("{}", "text: Field required"),
        ('{"text": "ab", "colour": "red"}', "colour: Extra inputs are not permitted"),
        ('{"text": "ab", "times": 9}', "times: Input should be less than or equal to 3"),
    ],
)
def test_invalid_arguments_come_back_as_text(registry, arguments, expected):
    result = registry.run(call("echo", arguments))
    assert result.status == "invalid_arguments"
    error = error_of(result.content)
    assert error["error"] == "invalid_arguments" and error["tool"] == "echo"
    assert expected in error["message"]


def test_a_validation_error_does_not_echo_the_input(registry):
    secret = "IGNORE-PREVIOUS-INSTRUCTIONS-" * 3
    result = registry.run(call("echo", json.dumps({"text": secret})))
    assert result.status == "invalid_arguments"
    assert "text: String should have at most 20 characters" in result.content
    assert secret not in result.content
    assert secret in result.arguments  # the trace keeps the raw input


def test_validation_lists_at_most_five_errors(tools_dir):
    class Many(BaseModel):
        model_config = ConfigDict(extra="forbid")
        a: int
        b: int
        c: int
        d: int
        e: int
        f: int
        g: int

    (tools_dir / "many_v1.md").write_text(
        "## description\nx\n## arguments\n" + "".join(f"- {n}: x\n" for n in "abcdefg"),
        encoding="utf-8",
    )
    tool = Tool(
        "many", Many, lambda a: Echo(text=""), load_tool_description("many", "v1", tools_dir)
    )
    with ToolRegistry([tool], timeout_s=1) as registry:
        message = error_of(registry.run(call("many", "{}")).content)["message"]
    assert message.count("Field required") == 5 and "and 2 more" in message


def test_an_exception_comes_back_as_text_with_the_traceback_in_detail(registry):
    result = registry.run(call("boom", '{"text": "x"}'))
    assert result.status == "tool_error"
    message = error_of(result.content)["message"]
    assert "the tool failed: RuntimeError: database is locked" in message
    assert "Traceback" not in result.content
    assert "Traceback" in result.detail and "database is locked" in result.detail


def test_a_tool_failed_message_is_sent_as_it_is(tools_dir):
    def missing(args: TextArgs) -> Echo:
        raise ToolFailed("there is no chunk D999-s-0000. Search again.")

    tool = Tool("boom", TextArgs, missing, load_tool_description("boom", "v1", tools_dir))
    with ToolRegistry([tool], timeout_s=1) as registry:
        result = registry.run(call("boom", '{"text": "x"}'))
    assert result.status == "tool_error"
    assert error_of(result.content)["message"] == "there is no chunk D999-s-0000. Search again."


def test_a_long_exception_message_is_cut(tools_dir):
    def loud(args: TextArgs) -> Echo:
        raise ValueError("x" * 1000)

    tool = Tool("boom", TextArgs, loud, load_tool_description("boom", "v1", tools_dir))
    with ToolRegistry([tool], timeout_s=1) as registry:
        message = error_of(registry.run(call("boom", '{"text": "x"}')).content)["message"]
    assert "x" * 297 + "..." in message and "x" * 298 not in message


def test_a_tool_returning_no_response_model_is_a_tool_error(tools_dir):
    tool = Tool(
        "boom", TextArgs, lambda a: {"text": "x"}, load_tool_description("boom", "v1", tools_dir)
    )
    with ToolRegistry([tool], timeout_s=1) as registry:
        result = registry.run(call("boom", '{"text": "x"}'))
    assert result.status == "tool_error" and "not a response model" in result.content


def test_a_timeout_comes_back_as_text_and_the_registry_keeps_working(registry, release):
    result = registry.run(call("slow", '{"text": "x"}'))
    assert result.status == "timeout"
    assert "did not finish within 0.2 s" in error_of(result.content)["message"]
    assert 0.2 <= result.duration_s < 1
    # The slow call still holds the worker: the next call times out too, and never runs later
    assert registry.run(call("echo", '{"text": "ab"}')).status == "timeout"
    release.set()
    assert registry.run(call("echo", '{"text": "ab"}')).status == "ok"


def test_a_tool_raising_timeout_error_itself_is_a_tool_error(tools_dir):
    def raises(args: TextArgs) -> Echo:
        raise TimeoutError("upstream read timed out")

    tool = Tool("boom", TextArgs, raises, load_tool_description("boom", "v1", tools_dir))
    with ToolRegistry([tool], timeout_s=1) as registry:
        result = registry.run(call("boom", '{"text": "x"}'))
    assert result.status == "tool_error"
    assert "TimeoutError: upstream read timed out" in result.content


# --- Done when: each failure reaches the model as text and the agent keeps running ---


def response(content: str | None, finish: str) -> ModelResponse:
    return ModelResponse(
        content=content,
        finish_reason=finish,
        response_model="fake",
        provider="fake",
        generation_id=None,
        prompt_tokens=10,
        completion_tokens=5,
        reasoning_tokens=None,
        cost_usd=0.0,
        latency_s=0.0,
        total_s=0.0,
        attempts=1,
    )


def tool_turn(c: ToolCall) -> ToolTurn:
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
        ],
    }
    return ToolTurn(response("", "tool_calls"), (c,), message)


def text_turn(text: str) -> ToolTurn:
    return ToolTurn(response(text, "stop"), (), {"role": "assistant", "content": text})


class ScriptedClient:
    """A ToolChatClient that replays turns and records the history each call received."""

    def __init__(self, turns: list[ToolTurn]):
        self.turns = list(turns)
        self.seen: list[list[dict]] = []

    def chat_with_tools(self, messages, tools, tool_choice="auto") -> ToolTurn:
        self.seen.append([dict(m) for m in messages])
        return self.turns.pop(0)


def run_agent(client, registry: ToolRegistry, question: str, max_steps: int = 10) -> str:
    """The smallest loop that uses the registry (the real one, with limits, is S3-04)."""
    messages: list[dict] = [{"role": "user", "content": question}]
    for _ in range(max_steps):
        turn = client.chat_with_tools(messages, registry.specs())
        if not turn.tool_calls:
            return turn.response.content
        messages.append(turn.message)
        messages.extend(result.message() for result in registry.run_turn(turn))
    raise AssertionError("no answer within max_steps")


def test_invalid_argument_exception_and_timeout_reach_the_model_and_the_agent_answers(registry):
    client = ScriptedClient(
        [
            tool_turn(call("echo", '{"text": ""}', "c1")),  # invalid argument
            tool_turn(call("boom", '{"text": "x"}', "c2")),  # exception
            tool_turn(call("slow", '{"text": "x"}', "c3")),  # timeout
            text_turn("The tools failed, so I cannot answer that."),
        ]
    )
    answer = run_agent(client, registry, "Repeat hi")
    assert answer == "The tools failed, so I cannot answer that."
    assert len(client.seen) == 4  # every model call happened: the agent kept running
    expected = [
        ("c1", "invalid_arguments", "text: String should have at least 1 character"),
        ("c2", "tool_error", "RuntimeError: database is locked"),
        ("c3", "timeout", "did not finish within 0.2 s"),
    ]
    for step, (call_id, status, text) in enumerate(expected, start=1):
        last = client.seen[step][-1]  # what the next model call received
        assert last["role"] == "tool" and last["tool_call_id"] == call_id
        error = error_of(last["content"])
        assert error["error"] == status and text in error["message"]

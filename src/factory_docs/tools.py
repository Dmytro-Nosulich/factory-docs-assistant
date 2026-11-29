"""Tool registry for the agent: descriptions, argument checks, and failures as text, S3-03.

A tool is a Pydantic argument model, a handler and a versioned description file
`prompts/tools/<tool>_<version>.md`. The file holds every word the model reads about the tool:
`## description` (what it does, when to call it, when not to, what it returns) and
`## arguments` (one `- name: text` line per argument, which goes into the JSON schema). The
argument model holds only types and limits, so a wording change is a new description version,
not a code change.

`ToolRegistry.run` never raises. Whatever happens (an unknown tool, arguments that are not
JSON or fail the model, an exception in the tool, a timeout), the model gets a short JSON text
it can act on, `{"error": ..., "tool": ..., "message": ...}`, and the agent keeps running. The
full traceback stays in `ToolResult.detail` for the trace (S3-04); it is not sent to the model.

Timeouts: each call runs on one worker thread, and the registry stops waiting after
`timeout_s`. Python cannot stop a thread, so a timed-out call keeps running in the background,
and the next call waits behind it (its own timeout still counts, and a call that times out
before it starts is cancelled). That is acceptable for
read-only tools only; a side-effect tool (S3-06) must not rely on it.
"""

import hashlib
import json
import re
import time
import traceback
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from factory_docs.models import ToolCall, ToolTurn
from factory_docs.prompts import PROMPTS

TOOL_PROMPTS = PROMPTS / "tools"
SECTION = re.compile(r"^## (\w+)[ \t]*$", re.MULTILINE)
ARGUMENT = re.compile(r"^- (\w+): (.+)$")
MAX_ERRORS = 5  # validation errors listed for the model
MAX_MESSAGE = 300  # characters of an exception message sent to the model

Status = Literal["ok", "unknown_tool", "invalid_arguments", "tool_error", "timeout"]


class ToolFailed(Exception):
    """A failure the tool explains to the model itself, e.g. an unknown chunk ID; the message
    is sent as it is."""


@dataclass(frozen=True)
class ToolDescription:
    name: str
    version: str
    description: str
    arguments: dict[str, str]  # argument name -> its description, in file order
    sha256: str  # first 12 hex characters of the file's hash, as for prompts


def parse_arguments(body: str) -> dict[str, str]:
    """`- name: text` lines; an indented line continues the argument above it."""
    arguments: dict[str, str] = {}
    name = None
    for line in body.splitlines():
        if not line.strip():
            continue
        match = ARGUMENT.match(line)
        if match:
            name = match.group(1)
            if name in arguments:
                raise ValueError(f"argument {name!r} is described twice")
            arguments[name] = match.group(2).strip()
        elif line.startswith((" ", "\t")) and name is not None:
            arguments[name] += " " + line.strip()
        else:
            raise ValueError(f"expected '- name: text' under '## arguments', found {line!r}")
    return arguments


def load_tool_description(
    name: str, version: str, tools_dir: Path = TOOL_PROMPTS
) -> ToolDescription:
    path = tools_dir / f"{name}_{version}.md"
    if not path.exists():
        available = sorted(p.stem.removeprefix(f"{name}_") for p in tools_dir.glob(f"{name}_*.md"))
        raise FileNotFoundError(f"no tool description {path.name}; available versions: {available}")
    text = path.read_text(encoding="utf-8")
    parts = SECTION.split(text)
    names = parts[1::2]
    if names != ["description", "arguments"]:
        raise ValueError(
            f"{path.name}: expected '## description', then '## arguments', found {names}"
        )
    bodies = [body.strip() for body in parts[2::2]]
    return ToolDescription(
        name=name,
        version=version,
        description=bodies[0],
        arguments=parse_arguments(bodies[1]),
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
    )


def drop_titles(schema: Any) -> Any:
    """The schema without Pydantic's generated `title` strings (noise for the model). A
    property that is itself called `title` is a dict, so it stays."""
    if isinstance(schema, dict):
        return {
            k: drop_titles(v)
            for k, v in schema.items()
            if not (k == "title" and isinstance(v, str))
        }
    if isinstance(schema, list):
        return [drop_titles(v) for v in schema]
    return schema


@dataclass(frozen=True)
class Tool:
    name: str
    args_model: type[BaseModel]  # must forbid extra fields
    handler: Callable[[Any], BaseModel]  # gets a validated args_model, returns a response model
    description: ToolDescription

    def __post_init__(self) -> None:
        if self.description.name != self.name:
            raise ValueError(f"tool {self.name!r} has the description of {self.description.name!r}")
        if self.args_model.model_config.get("extra") != "forbid":
            raise ValueError(f"{self.args_model.__name__} must forbid extra fields")
        fields, described = list(self.args_model.model_fields), list(self.description.arguments)
        if sorted(fields) != sorted(described):
            raise ValueError(
                f"{self.name} {self.description.version}: arguments {fields} in the model, "
                f"{described} in the description file"
            )

    def parameters(self) -> dict:
        """The JSON schema of the arguments, with the descriptions from the file."""
        schema = drop_titles(self.args_model.model_json_schema())
        schema.pop("description", None)  # the model's docstring is for us, not for the model
        for name, text in self.description.arguments.items():
            schema["properties"][name]["description"] = text
        return schema

    def spec(self) -> dict:
        """The tool in the OpenAI format `chat_with_tools` sends."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description.description,
                "parameters": self.parameters(),
            },
        }


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    arguments: str  # the raw JSON the model wrote
    status: Status
    content: str  # what the model gets back
    duration_s: float
    detail: str | None = None  # traceback or validation errors in full, for the trace only

    def message(self) -> dict:
        """The tool message to append to the history after the assistant message."""
        return {"role": "tool", "tool_call_id": self.call_id, "content": self.content}


def error_text(status: Status, tool: str, message: str) -> str:
    return json.dumps({"error": status, "tool": tool, "message": message}, ensure_ascii=False)


def validation_message(error: ValidationError) -> str:
    """One `field: problem` line per error, without the input values the model sent."""
    lines = []
    for item in error.errors(include_input=False, include_url=False):
        where = ".".join(str(part) for part in item["loc"]) or "arguments"
        lines.append(f"{where}: {item['msg']}")
    shown = lines[:MAX_ERRORS]
    if len(lines) > MAX_ERRORS:
        shown.append(f"and {len(lines) - MAX_ERRORS} more")
    return "invalid arguments: " + "; ".join(shown) + ". Fix them and call the tool again."


def cut(text: str, limit: int = MAX_MESSAGE) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


class ToolRegistry:
    def __init__(self, tools: Sequence[Tool], timeout_s: float):
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        names = [tool.name for tool in tools]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate tool names: {names}")
        self.tools = {tool.name: tool for tool in tools}
        self.timeout_s = timeout_s
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tool")

    def close(self) -> None:
        """Stop the worker; a call still running after a timeout is left to finish."""
        self._executor.shutdown(wait=False, cancel_futures=True)

    def __enter__(self) -> "ToolRegistry":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def specs(self) -> list[dict]:
        return [tool.spec() for tool in self.tools.values()]

    def versions(self) -> dict[str, dict[str, str]]:
        """Which description file each tool was described with, for the trace."""
        return {
            name: {"version": tool.description.version, "sha256": tool.description.sha256}
            for name, tool in self.tools.items()
        }

    def run(self, call: ToolCall, timeout_s: float | None = None) -> ToolResult:
        """timeout_s: a shorter wait than the registry's, e.g. the time left in an agent
        request (S3-04); never longer than the registry's own timeout."""
        start = time.perf_counter()
        limit = self.timeout_s if timeout_s is None else max(0.0, min(timeout_s, self.timeout_s))
        status, content, detail = self._run(call, limit)
        return ToolResult(
            call_id=call.id,
            name=call.name,
            arguments=call.arguments,
            status=status,
            content=content,
            duration_s=round(time.perf_counter() - start, 3),
            detail=detail,
        )

    def run_turn(self, turn: ToolTurn) -> list[ToolResult]:
        """Every tool call of one model turn, in order."""
        return [self.run(call) for call in turn.tool_calls]

    def _run(self, call: ToolCall, timeout_s: float) -> tuple[Status, str, str | None]:
        tool = self.tools.get(call.name)
        if tool is None:
            message = f"there is no tool {call.name!r}; the tools are: {', '.join(self.tools)}."
            return "unknown_tool", error_text("unknown_tool", call.name, message), None
        try:
            data = json.loads(call.arguments or "{}")
        except json.JSONDecodeError as e:
            message = (
                f"the arguments are not valid JSON ({e.msg} at character {e.pos}); "
                "send one JSON object."
            )
            return "invalid_arguments", error_text("invalid_arguments", call.name, message), str(e)
        if not isinstance(data, dict):
            message = "the arguments must be one JSON object."
            return "invalid_arguments", error_text("invalid_arguments", call.name, message), None
        try:
            args = tool.args_model.model_validate(data)
        except ValidationError as e:
            detail = str(e)
            return (
                "invalid_arguments",
                error_text("invalid_arguments", call.name, validation_message(e)),
                detail,
            )

        future = self._executor.submit(tool.handler, args)
        try:
            result = future.result(timeout=timeout_s)
        except TimeoutError:
            if not future.done():  # the wait timed out, not the tool raising TimeoutError
                future.cancel()  # still queued behind an earlier timed-out call: never run it
                message = (
                    f"the tool did not finish within {timeout_s:g} s. Do not repeat the "
                    "same call; try narrower arguments, or answer with what you have and say "
                    "what is missing."
                )
                return "timeout", error_text("timeout", call.name, message), None
            return self._failed(call.name, future.exception())
        except Exception as e:  # noqa: BLE001 - every tool failure goes back to the model
            return self._failed(call.name, e)
        if not isinstance(result, BaseModel):
            error = TypeError(f"{call.name} returned {type(result).__name__}, not a response model")
            return self._failed(call.name, error)
        return "ok", result.model_dump_json(), None

    def _failed(self, name: str, error: BaseException | None) -> tuple[Status, str, str | None]:
        if error is None:  # cannot happen for a done future that raised; kept for the type
            error = RuntimeError("unknown failure")
        if isinstance(error, ToolFailed):
            message = str(error)
        else:
            message = (
                f"the tool failed: {type(error).__name__}: {cut(str(error))}. Check the "
                "arguments, or answer with what you have and say what is missing."
            )
        detail = "".join(traceback.format_exception(error))
        return "tool_error", error_text("tool_error", name, message), detail

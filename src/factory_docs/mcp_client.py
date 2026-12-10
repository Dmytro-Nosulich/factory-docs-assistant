"""The agent as an MCP client, S3-08: our SDS registry server's tools in the agent's registry.

The agent starts the server (registry_server.py) as a subprocess with the same command as
`make mcp-server` and `scripts/mcp_call.py` (`server_parameters`), speaks MCP over its stdin and
stdout, lists its tools, and turns each one on `[agent] mcp_tools` into an `McpTool` for the
`ToolRegistry` (tools.py). The model sees them as functions like every other tool; MCP is the
boundary between the agent and the process that owns the data.

What the client takes from the server, and what it does not:
- Name, description and input schema come from the server's tool list, so the model reads what
  the server says. The hash of each listed tool goes into the trace (`McpTool.description`).
- Arguments are not checked here: the server is the authority on its own rules, and its
  `invalid_arguments` reply goes to the model as it is.
- The response is checked against the listed output schema (with `jsonschema`), so a changed
  format is `bad_response`. The SDK checks it too, but the `schema` fault (faults.py) acts after
  the SDK, like a server that changed its format.
- An error reply (`isError`) is passed to the model unchanged, with its `error` field as the
  status: `access_denied`, `invalid_arguments`, `unknown_tool` or `tool_error`.
- Retries: a tool whose annotations say read-only is `safe` and is retried on a timeout or a
  closed connection (tools.py); any other tool is treated as a side effect and never retried.
- `[agent] mcp_tools` is a client-side allowlist: a tool the server lists but the allowlist does
  not is ignored (the trace lists it), and an allowlisted tool the server does not list stops the
  start. So a server update cannot quietly give the agent a new tool.

Least privilege: the caller's groups are a start argument of the server, set here, never by the
model. The SDK passes only a few basic environment variables (HOME, PATH, ...) to the server, so
the server process never sees OPENROUTER_API_KEY. The server's log lines go to stderr.

Async (S4-04, decision 32): the agent loop and the SDK are both async, so `McpConnection` is an
async context manager on the caller's event loop, and a tool call is awaited directly, with no
thread portal. The SDK keeps anyio cancel scopes open for the life of the connection, so the
connection is opened and closed in the same task, and the registry awaits each call in that
task too (`asyncio.timeout`, not a new task).
"""

import hashlib
import json
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import mcp_types as types
from jsonschema import Draft202012Validator
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError

from factory_docs.tools import (
    MAX_ERRORS,
    BadResponse,
    ServiceUnavailable,
    Status,
    ToolDescription,
    ToolRefused,
    cut,
    error_text,
)

SERVER_MODULE = "factory_docs.registry_server"
SERVER_ERRORS: tuple[Status, ...] = (
    "access_denied",
    "invalid_arguments",
    "unknown_tool",
    "tool_error",
)
MAX_SERVER_TEXT = 2000  # characters of an error reply passed on to the model
SDK_SCHEMA_ERRORS = ("Invalid structured content", "did not return structured content")


class McpStartError(Exception):
    """The MCP server did not start, or does not list a tool the agent needs."""


def server_parameters(
    groups: Sequence[str] | None = None, database: Path | None = None
) -> StdioServerParameters:
    """The command that starts our registry server: the same for the agent, mcp_call.py and the
    tests. groups: the caller's access groups (default: the server's `[registry]
    caller_groups`)."""
    args = ["-m", SERVER_MODULE]
    if groups:
        args += ["--groups", ",".join(groups)]
    if database is not None:
        args += ["--database", str(database)]
    return StdioServerParameters(command=sys.executable, args=args)


def schema_lines(errors: Sequence[Any]) -> str:
    """One `field: problem` line per jsonschema error (at most MAX_ERRORS), without the values:
    a missing or unexpected field is named, any other error gives only the rule it broke."""
    lines = []
    for error in errors:
        where = ".".join(str(part) for part in error.absolute_path) or "response"
        if error.validator in ("required", "additionalProperties"):
            problem = error.message
        else:
            problem = f"fails the {error.validator!r} rule"
        lines.append(f"{where}: {problem}")
    shown = lines[:MAX_ERRORS]
    if len(lines) > MAX_ERRORS:
        shown.append(f"and {len(lines) - MAX_ERRORS} more")
    return "; ".join(shown)


def error_status(text: str) -> Status | None:
    """The status of a server error reply in our format (`{"error": ..., "message": ...}`, one
    of SERVER_ERRORS); None for any other text."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    return error if error in SERVER_ERRORS and isinstance(data.get("message"), str) else None


class McpConnection:
    """One running MCP server and a client session to it (`async with`)."""

    def __init__(self, params: StdioServerParameters, timeout_s: float):
        self.params = params
        self.timeout_s = timeout_s
        self.client: Client | None = None
        self.tools: list[types.Tool] = []
        self.server_name = "unknown"
        self.server_version = "unknown"
        self.start_s: float | None = None
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> "McpConnection":
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def command(self) -> list[str]:
        """The start command for the trace, with `python` for the local interpreter path."""
        return ["python", *self.params.args]

    async def open(self) -> None:
        start = time.perf_counter()
        try:
            client = Client(self.params, read_timeout_seconds=self.timeout_s)
            self.client = await self._stack.enter_async_context(client)
            self.tools = await self._list_tools()
        except Exception as error:  # an ExceptionGroup from the SDK when the server exits
            await self._stack.aclose()
            self.client = None
            raise McpStartError(
                f"the MCP server did not start ({' '.join(self.command())}): "
                f"{first_cause(error)}. Its own message is above, e.g. build the registry with "
                "`make registry`."
            ) from error
        self.start_s = round(time.perf_counter() - start, 3)
        info = self.client.server_info
        if info is not None:
            self.server_name, self.server_version = info.name, info.version

    async def _list_tools(self) -> list[types.Tool]:
        tools: list[types.Tool] = []
        cursor = None
        while True:
            page = await self.client.list_tools(cursor=cursor)
            tools += page.tools
            cursor = page.next_cursor
            if cursor is None:
                return tools

    async def close(self) -> None:
        """Stop the session and the server process."""
        try:
            await self._stack.aclose()
        finally:
            self.client = None

    async def call(self, name: str, arguments: dict) -> dict:
        """One tool call: the structured result, or ToolRefused (the server's error reply),
        ServiceUnavailable (timeout, closed connection) or BadResponse."""
        if self.client is None:
            raise ServiceUnavailable("closed", "the MCP connection is closed")
        try:
            result = await self.client.call_tool(name, arguments)
        except MCPError as error:
            if error.code == types.REQUEST_TIMEOUT:
                raise ServiceUnavailable("timeout", f"{name}: {error.message}") from error
            if error.code == types.CONNECTION_CLOSED:
                raise ServiceUnavailable("closed", f"{name}: {error.message}") from error
            raise
        except RuntimeError as error:  # the SDK's own output schema check
            if any(marker in str(error) for marker in SDK_SCHEMA_ERRORS):
                lines = "response: failed the listed output schema"
                raise BadResponse(lines, str(error)) from error
            raise
        text = "".join(c.text for c in result.content if isinstance(c, types.TextContent))
        if result.is_error:
            status = error_status(text)
            if status is None:  # not our error format: wrap it, so the model gets one format
                message = cut(text.strip(), MAX_SERVER_TEXT) or "the server sent no text."
                raise ToolRefused("tool_error", error_text("tool_error", name, message))
            raise ToolRefused(status, cut(text, MAX_SERVER_TEXT))
        if not isinstance(result.structured_content, dict):
            raise BadResponse("response: no structured content", cut(text, MAX_SERVER_TEXT))
        return result.structured_content

    def info(self, used: Sequence[str]) -> dict:
        """What the trace records about the server and its tools."""
        return {
            "server": self.server_name,
            "version": self.server_version,
            "command": self.command(),
            "start_s": self.start_s,
            "tools_listed": [t.name for t in self.tools],
            "tools_used": list(used),
        }


def first_cause(error: BaseException) -> str:
    """The first leaf of an exception group, as `Type: message`."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return f"{type(error).__name__}: {error}"


@dataclass(frozen=True)
class McpTool:
    """A tool the MCP server lists, as the registry runs it (tools.AgentTool)."""

    name: str
    # gets the arguments dict, returns the structured result (awaited, S4-04)
    handler: Callable[[Any], Awaitable[dict]]
    description: ToolDescription
    input_schema: dict
    output_schema: dict | None
    safe: bool  # the server says read-only: a retry cannot do harm
    side_effect: bool = False
    # S3-09: the SDS registry holds what a model extracted from the documents, so its replies
    # are document text and go to the model wrapped as data
    untrusted_output: bool = True

    def spec(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description.description,
                "parameters": self.input_schema,
            },
        }

    def parse(self, data: dict) -> dict:
        """The arguments as they are: the server checks them and says what is wrong."""
        return data

    def check(self, result: dict) -> str:
        if self.output_schema is not None:
            validator = Draft202012Validator(self.output_schema)
            errors = sorted(validator.iter_errors(result), key=lambda e: list(e.absolute_path))
            if errors:
                detail = "\n".join(f"{list(e.absolute_path)}: {e.message}" for e in errors)
                raise BadResponse(schema_lines(errors), detail)
        return json.dumps(result, ensure_ascii=False)


def tool_from_listing(tool: types.Tool, connection: McpConnection) -> McpTool:
    listing = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
    listed = json.dumps(listing, ensure_ascii=False, sort_keys=True)
    properties = (tool.input_schema or {}).get("properties", {})
    read_only = bool(tool.annotations and tool.annotations.read_only_hint)
    return McpTool(
        name=tool.name,
        handler=partial(connection.call, tool.name),
        description=ToolDescription(
            name=tool.name,
            version=f"mcp:{connection.server_name}/{connection.server_version}",
            description=tool.description or "",
            arguments={k: (v or {}).get("description", "") for k, v in properties.items()},
            sha256=hashlib.sha256(listed.encode("utf-8")).hexdigest()[:12],
        ),
        input_schema=tool.input_schema,
        output_schema=tool.output_schema,
        safe=read_only,
        side_effect=not read_only,
    )


def mcp_agent_tools(connection: McpConnection, allowed: Sequence[str]) -> list[McpTool]:
    """The allowlisted tools of the server, in allowlist order."""
    listed = {tool.name: tool for tool in connection.tools}
    missing = [name for name in allowed if name not in listed]
    if missing:
        raise McpStartError(
            f"the MCP server does not list {missing} ([agent] mcp_tools); it lists {sorted(listed)}"
        )
    return [tool_from_listing(listed[name], connection) for name in allowed]

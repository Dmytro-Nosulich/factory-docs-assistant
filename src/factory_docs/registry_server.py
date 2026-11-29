"""Our MCP server, S3-07 (decision 23): the SDS registry over stdio.

Usage: uv run python -m factory_docs.registry_server [--groups public,ehs] [--database PATH]

The client (the agent in S3-08, `scripts/mcp_call.py`, the tests) starts this module as a
subprocess and speaks MCP over its stdin and stdout, so nothing but protocol messages may be
written to stdout: logs go to stderr.

Built on the SDK's low-level `Server` (user's choice, 2026-11-29), not its decorator API: the
tool list is made from our own `Tool`s (the argument model and the versioned description file in
`prompts/tools/`, as for the S3-03 tools), and every call goes through `RegistryService.call`,
which validates the arguments with our Pydantic model and applies the access groups. The SDK
only carries the messages.

Least privilege: the caller's access groups and the database path are start arguments, set by
whoever starts the server, never by a tool argument. Both tools are read-only (and say so in
their MCP annotations), and the database is opened read-only (registry.py).
"""

import argparse
import logging
import sys
from pathlib import Path

import anyio
import mcp_types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from factory_docs.config import load_config
from factory_docs.registry import RegistryResult, RegistryService
from factory_docs.tools import drop_titles

NAME = "sds-registry"
VERSION = "1"
READ_ONLY = types.ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

log = logging.getLogger(NAME)


def output_schema() -> dict:
    return drop_titles(RegistryResult.model_json_schema())


def mcp_tools(service: RegistryService) -> list[types.Tool]:
    return [
        types.Tool(
            name=tool.name,
            description=tool.description.description,
            input_schema=tool.parameters(),
            output_schema=output_schema(),
            annotations=READ_ONLY,
        )
        for tool in service.tools()
    ]


def build_server(service: RegistryService) -> Server:
    tools = mcp_tools(service)

    async def list_tools(ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        reply = service.call(params.name, params.arguments)
        log.info("call %s -> %s", params.name, reply.status)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=reply.text)],
            structured_content=reply.structured,
            is_error=reply.is_error,
        )

    return Server(
        NAME,
        version=VERSION,
        instructions="A read-only registry of the corpus safety data sheets, with access groups.",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


async def serve(service: RegistryService) -> None:
    server = build_server(service)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def parse_groups(text: str) -> list[str]:
    return [g.strip() for g in text.split(",") if g.strip()]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--groups", help="the caller's access groups (default: [registry])")
    parser.add_argument("--database", type=Path, help="registry file (default: [registry])")
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(name)s: %(message)s")
    config = load_config()
    groups = parse_groups(args.groups) if args.groups else None
    try:
        service = RegistryService.open(config, args.database, groups)
    except (FileNotFoundError, ValueError) as error:
        print(f"{NAME}: {error}", file=sys.stderr)
        raise SystemExit(2) from None
    log.info("caller groups: %s", ", ".join(sorted(service.caller_groups)))
    try:
        anyio.run(serve, service)
    finally:
        service.close()


if __name__ == "__main__":
    main()

"""Call one tool of our MCP server (the SDS registry, S3-07) over stdio, with no model call.

Usage: uv run python scripts/mcp_call.py --name lookup_product --args '{"name": "stickstoff"}'
       [--groups public,ehs] [--pretty]
       uv run python scripts/mcp_call.py --list
Starts `python -m factory_docs.registry_server` as a subprocess, exactly as an MCP client does,
then prints the tool list (--list) or one call's error flag and reply text. --groups sets the
caller's access groups when the server starts. Free: the registry is a local file.
"""

import argparse
import json
import sys

import anyio
from mcp import Client
from mcp.client.stdio import StdioServerParameters


def server_parameters(groups: str | None) -> StdioServerParameters:
    args = ["-m", "factory_docs.registry_server"]
    if groups:
        args += ["--groups", groups]
    return StdioServerParameters(command=sys.executable, args=args)


async def run(args: argparse.Namespace) -> int:
    async with Client(server_parameters(args.groups)) as client:
        if args.list:
            for tool in (await client.list_tools()).tools:
                print(
                    json.dumps(
                        tool.model_dump(mode="json", by_alias=True, exclude_none=True),
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            return 0
        result = await client.call_tool(args.name, json.loads(args.args))
        text = "".join(c.text for c in result.content if c.type == "text")
        if args.pretty:
            text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        print(f"is_error: {result.is_error}")
        print(text)
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="print the tool list")
    parser.add_argument("--name", help="tool name: lookup_product or find_by_cas")
    parser.add_argument("--args", default="{}", help="the arguments as JSON")
    parser.add_argument("--groups", help="the caller's access groups, e.g. public,ehs")
    parser.add_argument("--pretty", action="store_true", help="indent the JSON reply")
    args = parser.parse_args()
    if not args.list and not args.name:
        parser.error("give --name and --args, or --list")
    raise SystemExit(anyio.run(run, args))


if __name__ == "__main__":
    main()

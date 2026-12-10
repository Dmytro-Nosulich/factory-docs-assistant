"""The agent as an MCP client (S3-08): the registry server started over stdio with the shared
command, its tools in the agent's ToolRegistry, every reply status, faults, a dead server, the
client-side allowlist, the server's environment, and one agent request that is denied on both
routes (registry and search). A tiny registry from registry_helpers and an in-memory index; no
model calls."""

import json
import sys
from pathlib import Path

import mcp_types as types
import pytest
from agent_helpers import PROMPT, ScriptedClient, text_turn, tool_turn
from index_helpers import HashEmbedder, build, make_chunk
from qdrant_client import QdrantClient
from registry_helpers import RESTRICTED, TEST_CONFIG, build_test_registry

from factory_docs.agent import Limits, Prices, run_agent
from factory_docs.chunking import Chunk
from factory_docs.config import ROOT
from factory_docs.corpus_tools import agent_registry
from factory_docs.faults import parse_faults, with_faults
from factory_docs.mcp_client import (
    McpConnection,
    McpStartError,
    McpTool,
    error_status,
    mcp_agent_tools,
    server_parameters,
    tool_from_listing,
)
from factory_docs.models import ToolCall
from factory_docs.registry import RegistryService
from factory_docs.retriever import Retriever
from factory_docs.review_tickets import review_tickets_for
from factory_docs.tools import ToolRegistry, load_tool_description

TOOLS = ["lookup_product", "find_by_cas"]

# A test server: the real registry server with one tool call changed. `env` answers whether the
# server process sees OPENROUTER_API_KEY; `die` exits the process on find_by_cas.
PROBE_SERVER = """
import json, os, sys
from factory_docs import registry_server
from factory_docs.registry import Reply, RegistryService

mode, real = sys.argv[1], RegistryService.call

def call(self, name, arguments):
    if mode == "die" and name == "find_by_cas":
        os._exit(1)
    if mode == "env" and name == "lookup_product":
        seen = "OPENROUTER_API_KEY" in os.environ
        return Reply(True, json.dumps({"error": "tool_error", "message": f"key seen: {seen}"}))
    return real(self, name, arguments)

RegistryService.call = call
registry_server.main(sys.argv[2:])
"""


@pytest.fixture
def database(tmp_path) -> Path:
    return build_test_registry(tmp_path)


@pytest.fixture
async def connection(database):
    """An async fixture (S4-04): the anyio plugin opens and closes it in the test's task."""
    params = server_parameters(["public"], database)
    async with McpConnection(params, timeout_s=10) as connection:
        yield connection


def registry_of(tools, faults="") -> ToolRegistry:
    return ToolRegistry(with_faults(tools, parse_faults(faults)), 10, max_retries=2, backoff_s=0)


async def call(registry: ToolRegistry, tool: str, **arguments):
    return await registry.run(ToolCall(id="c1", name=tool, arguments=json.dumps(arguments)))


def probe(tmp_path: Path, mode: str, database: Path) -> McpConnection:
    script = tmp_path / "probe_server.py"
    script.write_text(PROBE_SERVER, encoding="utf-8")
    args = [str(script), mode, "--groups", "public", "--database", str(database)]
    params = server_parameters().model_copy(update={"args": args})
    return McpConnection(params, timeout_s=10)


# --- start and tool list ---


def test_the_shared_command_starts_the_registry_server_module(database):
    params = server_parameters(["public", "ehs"], database)
    assert params.command == sys.executable
    assert params.args == [
        "-m",
        "factory_docs.registry_server",
        "--groups",
        "public,ehs",
        "--database",
        str(database),
    ]
    assert params.env is None  # the SDK then passes only its safe default variables


@pytest.mark.anyio
async def test_the_agent_lists_the_servers_tools_and_describes_them_as_the_server_does(
    connection,
):
    assert [t.name for t in connection.tools] == TOOLS
    info = connection.info([])
    assert (info["server"], info["version"]) == ("sds-registry", "1")
    assert info["command"][:3] == ["python", "-m", "factory_docs.registry_server"]
    assert info["start_s"] > 0
    tools = mcp_agent_tools(connection, TOOLS)
    for tool, listed in zip(tools, connection.tools, strict=True):
        spec = tool.spec()["function"]
        assert spec["parameters"] == listed.input_schema
        description = load_tool_description(tool.name, "v1").description
        assert spec["description"] == description
        assert tool.description.version == "mcp:sds-registry/1"
        assert tool.safe and not tool.side_effect  # read-only annotations


@pytest.mark.anyio
async def test_the_allowlist_drops_unlisted_tools_and_a_missing_one_stops_the_start(connection):
    assert [t.name for t in mcp_agent_tools(connection, ["find_by_cas"])] == ["find_by_cas"]
    with pytest.raises(McpStartError, match="does not list \\['drop_table'\\]"):
        mcp_agent_tools(connection, ["find_by_cas", "drop_table"])


@pytest.mark.anyio
async def test_a_server_that_cannot_start_is_a_clear_start_error(tmp_path):
    params = server_parameters(["public"], tmp_path / "missing.sqlite")
    with pytest.raises(McpStartError, match="did not start"):
        await McpConnection(params, timeout_s=10).open()


@pytest.mark.anyio
async def test_the_server_process_does_not_get_the_api_key(tmp_path, database, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-value-not-a-real-key")
    async with probe(tmp_path, "env", database) as connection:
        result = await call(
            registry_of(mcp_agent_tools(connection, TOOLS)), "lookup_product", name="x1"
        )
    assert result.status == "tool_error"
    assert json.loads(result.content)["message"] == "key seen: False"


def test_a_tool_the_server_does_not_mark_read_only_is_never_retried():
    listed = types.Tool(
        name="write_thing",
        description="Writes.",
        input_schema={"type": "object", "properties": {}},
        annotations=types.ToolAnnotations(read_only_hint=False),
    )
    tool = tool_from_listing(listed, McpConnection(server_parameters(), 1))
    assert isinstance(tool, McpTool)
    assert not tool.safe and tool.side_effect


# --- reply statuses over stdio ---


@pytest.mark.anyio
async def test_a_found_record_comes_back_as_ok_with_its_data(connection):
    result = await call(
        registry_of(mcp_agent_tools(connection, TOOLS)), "find_by_cas", cas="7727-37-9"
    )
    assert result.status == "ok"
    assert [r["doc_id"] for r in json.loads(result.content)["records"]] == ["D901", "D902"]


@pytest.mark.anyio
async def test_access_denied_is_passed_to_the_model_as_the_server_wrote_it(connection, database):
    result = await call(
        registry_of(mcp_agent_tools(connection, TOOLS)), "find_by_cas", cas="7664-93-9"
    )
    service = RegistryService.open(TEST_CONFIG, database, ["public"])
    expected = service.call("find_by_cas", {"cas": "7664-93-9"})
    service.close()
    assert result.status == "access_denied"
    assert result.content == expected.text
    assert RESTRICTED not in result.content and "UN1830" not in result.content
    assert len(result.attempts) == 1  # a denial is never retried


@pytest.mark.anyio
async def test_a_mixed_result_is_ok_and_counts_the_withheld(connection):
    result = await call(
        registry_of(mcp_agent_tools(connection, TOOLS)), "find_by_cas", cas="67-63-0"
    )
    data = json.loads(result.content)
    assert result.status == "ok"
    assert [r["doc_id"] for r in data["records"]] == ["D904"]
    assert (data["withheld"], data["withheld_groups"]) == (1, ["ehs"])


@pytest.mark.anyio
async def test_invalid_arguments_come_from_the_server(connection):
    registry = registry_of(mcp_agent_tools(connection, TOOLS))
    result = await call(registry, "find_by_cas", cas="7727-37-8")
    assert result.status == "invalid_arguments"
    assert "check digit" in json.loads(result.content)["message"]
    assert (await call(registry, "lookup_product", name="x", extra=1)).status == "invalid_arguments"


@pytest.mark.anyio
async def test_a_changed_format_is_a_bad_response_without_values(connection):
    registry = registry_of(mcp_agent_tools(connection, TOOLS), "schema")
    result = await call(registry, "find_by_cas", cas="7727-37-9")
    message = json.loads(result.content)["message"]
    assert result.status == "bad_response"
    assert "'doc_id' is a required property" in message
    assert "Stickstoff" not in message and "Nitrogen" not in message


@pytest.mark.anyio
async def test_a_503_on_the_first_attempt_recovers_on_the_retry(connection):
    registry = registry_of(mcp_agent_tools(connection, TOOLS), "503:1")
    result = await call(registry, "find_by_cas", cas="7727-37-9")
    assert result.status == "ok"
    assert [a["error"] for a in result.attempts] == ["HTTP 503", None]


@pytest.mark.anyio
async def test_a_dead_server_is_unavailable_after_the_retries(tmp_path, database):
    async with probe(tmp_path, "die", database) as connection:
        registry = registry_of(mcp_agent_tools(connection, TOOLS))
        result = await call(registry, "find_by_cas", cas="7727-37-9")
    assert result.status == "unavailable"
    assert len(result.attempts) == 3
    assert "closed the connection" in json.loads(result.content)["message"]


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ('{"error": "access_denied", "tool": "x", "message": "no"}', "access_denied"),
        ('{"error": "something_else", "message": "no"}', None),
        ('{"error": "access_denied"}', None),
        ("plain text", None),
        ("[1]", None),
    ],
)
def test_only_our_error_format_keeps_its_status(text, status):
    assert error_status(text) == status


# --- one agent request: denied in the registry and hidden in the search ---


@pytest.fixture
def retriever():
    with (ROOT / "data" / "chunks" / "chunks.jsonl").open(encoding="utf-8") as f:
        base = Chunk.model_validate_json(f.readline())
    client = QdrantClient(":memory:")
    texts = {
        "D903-s-0000": "Sulfuric acid 96 % UN1830 corrosive.",
        "D904-s-0000": "Visor cleaner with propan-2-ol.",
    }
    chunks = [
        make_chunk(base, cid, text, doc_id=cid[:4], index=0, language="en", doc_type="sds")
        for cid, text in texts.items()
    ]
    build(client, "structure", chunks)
    yield Retriever(TEST_CONFIG, client, "structure", HashEmbedder(), None)
    client.close()


@pytest.mark.anyio
async def test_a_denied_record_has_no_second_route_through_the_search(
    connection, retriever, tmp_path
):
    question = "Which products contain CAS 7664-93-9, and what is their UN number?"
    tickets = review_tickets_for(TEST_CONFIG, None, question, outbox=tmp_path / "outbox.jsonl")
    client = ScriptedClient(
        [
            tool_turn(ToolCall("c1", "find_by_cas", '{"cas": "7664-93-9"}')),
            tool_turn(ToolCall("c2", "search_corpus", '{"query": "sulfuric acid UN1830"}')),
            tool_turn(ToolCall("c3", "read_chunk", '{"chunk_id": "D903-s-0000"}')),
            text_turn("Access to that record was denied for your access level."),
        ]
    )
    tools = mcp_agent_tools(connection, TOOLS)
    with agent_registry(
        TEST_CONFIG, retriever, tickets, mcp_tools=tools, caller_groups=["public"]
    ) as registry:
        assert {"search_corpus", "read_chunk", "lookup_product", "find_by_cas"} <= set(
            registry.tools
        )
        limits = Limits(max_steps=6, max_tokens=100000, max_usd=1.0, request_timeout_s=60)
        run = await run_agent(question, client, registry, PROMPT, limits, Prices(0.1, 0.5))
    results = [r for s in run.trace["steps"] for r in s.get("tool_results", [])]
    assert [r["status"] for r in results] == ["access_denied", "ok", "access_denied"]
    hits = json.loads(results[1]["content"])["hits"]
    assert [hit["doc_id"] for hit in hits] == ["D904"]  # D903 is left out before ranking
    assert all("UN1830" not in hit["text"] for hit in hits)
    assert "UN1830" not in results[0]["content"] + results[2]["content"]
    assert run.trace["tools"]["find_by_cas"]["version"] == "mcp:sds-registry/1"
    assert run.stop_reason == "answered"


# --- untrusted data (S3-09) ---


@pytest.mark.anyio
async def test_a_registry_record_is_document_data_and_goes_to_the_model_wrapped(connection):
    registry = registry_of(mcp_agent_tools(connection, TOOLS))
    ok = await call(registry, "find_by_cas", cas="7727-37-9")
    assert ok.status == "ok" and ok.untrusted
    assert ok.message()["content"].startswith("Document data from find_by_cas.")
    assert "<<<DOCUMENT_DATA " in ok.message()["content"]
    denied = await call(registry, "find_by_cas", cas="7664-93-9")
    assert denied.status == "access_denied" and not denied.untrusted  # the server's own text
    assert denied.message()["content"] == denied.content

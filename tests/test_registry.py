"""The SDS registry and our MCP server (S3-07): each restriction (invalid input, a denied record,
read-only), the build, the matching, and the server over MCP, in process and over stdio as a
client starts it. A tiny fake stage 1 run in tmp_path, plus one build from the real committed
run; no model calls."""

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from pydantic import ValidationError

from factory_docs.config import Config, RegistrySettings, load_config
from factory_docs.registry import (
    FindByCasArgs,
    LookupProductArgs,
    Registry,
    RegistryService,
    build_registry,
    cas_check_digit_ok,
)
from factory_docs.registry_server import build_server, main

CONFIG = load_config()
RUN_ID = "20990101T000000Z_haiku-5.5_v2"
RESTRICTED = "D903"


def component(name, cas, low=None, high=None):
    concentration = (
        None if low is None and high is None else {"min": low, "max": high, "unit": "percent"}
    )
    return {"name": name, "cas_number": cas, "concentration": concentration}


def sds(name, language="en", signal="warning", components=(), hazards=(), flash=None, un=None):
    return {
        "product_name": name,
        "language": language,
        "signal_word": signal,
        "physical_state": "liquid",
        "components": list(components),
        "hazard_statements": [{"code": c, "text": t} for c, t in hazards],
        "flash_point": flash,
        "un_number": un,
        "revision_date": "2024-01-31",
    }


OUTPUTS = {
    "D901": sds(
        "Stickstoff, verdichtet",
        "de",
        components=[component("Stickstoff", "7727-37-9", 99.5)],
        hazards=[("H280", "Enthält Gas unter Druck")],
        un="UN1066",
    ),
    "D902": sds("Nitrogen, compressed", components=[component("Nitrogen", "7727-37-9", 99.5)]),
    "D903": sds(
        "Sulfuric acid 96 %",
        signal="danger",
        components=[
            component("sulfuric acid", "7664-93-9", 93, 99.5),
            component("2-propanol", "67-63-0", 1),
        ],
        hazards=[("H314", "Causes severe skin burns and eye damage")],
        un="UN1830",
    ),
    "D904": sds(
        "Visor cleaner",
        components=[component("propan-2-ol", "67-63-0", None, 5)],
        flash={"min": 65.0, "max": None, "unit": "celsius"},
    ),
    "D905": None,  # an invalid extraction: skipped
    "D906": sds("Antifreeze"),
    "D907": sds("Antifreeze Coolant Plus"),
}


def write_run(runs_dir: Path) -> Path:
    run_dir = runs_dir / RUN_ID
    run_dir.mkdir(parents=True)
    summary = {
        "run_id": RUN_ID,
        "model": {"key": "haiku-5.5"},
        "prompt": {"name": "extract", "version": "v2", "sha256": "abc123def456"},
        "docs": list(OUTPUTS),
    }
    (run_dir / "run.json").write_text(json.dumps(summary), encoding="utf-8")
    for doc_id, output in OUTPUTS.items():
        record = {
            "doc_id": doc_id,
            "status": "valid" if output else "invalid",
            "final_status": "valid" if output else "invalid",
            "output": output,
            "repair": None,
        }
        (run_dir / f"{doc_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return runs_dir


def config_with(**registry) -> Config:
    settings = CONFIG.registry.model_copy(update={"restricted": {"ehs": [RESTRICTED]}, **registry})
    return CONFIG.model_copy(update={"registry": settings})


TEST_CONFIG = config_with()


@pytest.fixture
def database(tmp_path) -> Path:
    path = tmp_path / "registry" / "sds.sqlite"
    build_registry(TEST_CONFIG, write_run(tmp_path / "runs"), path, RUN_ID)
    return path


@pytest.fixture
def service(database):
    service = RegistryService.open(TEST_CONFIG, database)
    yield service
    service.close()


def reply_json(reply) -> dict:
    return json.loads(reply.text)


# --- build ---------------------------------------------------------------------------------------


def test_build_writes_every_valid_record_with_its_group(tmp_path):
    path = tmp_path / "sds.sqlite"
    report = build_registry(TEST_CONFIG, write_run(tmp_path / "runs"), path, RUN_ID)
    assert report.records == 6
    assert report.skipped == ["D905"]
    assert report.groups == {"public": 5, "ehs": 1}
    assert report.components == 5 and report.without_cas == 0
    with sqlite3.connect(path) as connection:
        groups = dict(connection.execute("SELECT doc_id, access_group FROM products"))
        meta = dict(connection.execute("SELECT key, value FROM meta"))
    assert groups[RESTRICTED] == "ehs" and groups["D901"] == "public"
    assert meta["source_run"] == RUN_ID and meta["prompt_version"] == "v2"


def test_a_rebuild_gives_the_same_bytes(tmp_path):
    runs = write_run(tmp_path / "runs")
    first, second = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    build_registry(TEST_CONFIG, runs, first, RUN_ID)
    build_registry(TEST_CONFIG, runs, second, RUN_ID)
    assert (
        hashlib.sha256(first.read_bytes()).digest() == hashlib.sha256(second.read_bytes()).digest()
    )
    assert not list(tmp_path.glob(".*.tmp"))  # the temporary file is gone


def test_a_restricted_document_missing_from_the_run_fails_the_build(tmp_path):
    config = config_with(restricted={"ehs": ["D999"]})
    with pytest.raises(ValueError, match="D999"):
        build_registry(config, write_run(tmp_path / "runs"), tmp_path / "x.sqlite", RUN_ID)
    assert not (tmp_path / "x.sqlite").exists()


def test_the_real_build_has_all_35_sds_and_two_restricted(tmp_path):
    path = tmp_path / "sds.sqlite"
    report = build_registry(CONFIG, path=path)
    assert report.run_id.endswith("_haiku-5.5_v2")
    assert report.records == 35 and report.skipped == []
    assert report.groups == {"public": 33, "ehs": 2}
    assert report.bad_check_digit == [("D055", "457-32-0"), ("D059", "915-68-7")]
    service = RegistryService.open(CONFIG, path)
    try:
        denied = service.call("find_by_cas", {"cas": "7664-93-9"})  # D054, sulfuric acid
        assert denied.status == "access_denied"
        mixed = reply_json(service.call("find_by_cas", {"cas": "67-63-0"}))
        assert [r["doc_id"] for r in mixed["records"]] == ["D008"]
        assert mixed["withheld"] == 1  # D064
    finally:
        service.close()


# --- read-only -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO products (doc_id, product_name, name_norm, language, signal_word, "
        "access_group) VALUES ('D999', 'x', 'x', 'en', 'none', 'public')",
        "UPDATE products SET access_group = 'public' WHERE doc_id = 'D903'",
        "DELETE FROM products",
        "DROP TABLE products",
        "CREATE TABLE notes (text TEXT)",
    ],
)
def test_the_registry_cannot_write_even_with_query_only_switched_off(database, statement):
    before = database.read_bytes()
    registry = Registry.open(database)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly|read-only|query_only"):
            registry.connection.execute(statement)
        registry.connection.execute("PRAGMA query_only = OFF")  # mode=ro still holds
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            registry.connection.execute(statement)
    finally:
        registry.close()
    assert database.read_bytes() == before


def test_opening_a_missing_registry_fails_and_creates_nothing(tmp_path):
    missing = tmp_path / "none.sqlite"
    with pytest.raises(FileNotFoundError, match="make registry"):
        Registry.open(missing)
    assert not missing.exists()


def test_the_server_does_not_start_without_a_registry(tmp_path, capsys):
    with pytest.raises(SystemExit) as stop:
        main(["--database", str(tmp_path / "none.sqlite")])
    assert stop.value.code == 2
    assert "make registry" in capsys.readouterr().err


def test_sql_in_a_name_is_only_words(service):
    reply = reply_json(
        service.call("lookup_product", {"name": "x' OR 1=1; DROP TABLE products --"})
    )
    assert reply["records"] == [] and reply["withheld"] == 0


# --- input validation ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool, arguments, problem",
    [
        ("lookup_product", {"name": "ab"}, "name: String should have at least 3 characters"),
        ("lookup_product", {"name": "x" * 101}, "name: String should have at most 100 characters"),
        (
            "lookup_product",
            {"name": "Stick\x00stoff"},
            "name: Value error, must not contain control",
        ),
        ("lookup_product", {"name": "%%%"}, "name: Value error, must contain a letter or a digit"),
        ("lookup_product", {"name": 42}, "name: Input should be a valid string"),
        ("lookup_product", {}, "name: Field required"),
        ("lookup_product", {"name": "Stickstoff", "groups": ["ehs"]}, "groups: Extra inputs"),
        ("find_by_cas", {"cas": "7727379"}, "cas: Value error, must look like 7727-37-9"),
        ("find_by_cas", {"cas": "7727-37-8"}, "cas: Value error, the check digit is wrong"),
        ("find_by_cas", {"cas": "'; DROP TABLE x"}, "cas: "),
        ("find_by_cas", {"cas": "7727-37-9", "sql": "SELECT 1"}, "sql: Extra inputs"),
    ],
)
def test_invalid_arguments_get_the_field_and_problem_without_the_value(
    service, tool, arguments, problem
):
    reply = service.call(tool, arguments)
    assert reply.is_error and reply.status == "invalid_arguments" and reply.structured is None
    body = reply_json(reply)
    assert body["error"] == "invalid_arguments" and body["tool"] == tool
    assert problem in body["message"]
    for value in arguments.values():
        if isinstance(value, str) and len(value) > 3:
            assert value not in body["message"]  # the input is never echoed


def test_an_unknown_tool_is_refused(service):
    reply = service.call("run_sql", {"query": "SELECT * FROM products"})
    assert reply.is_error and reply.status == "unknown_tool"


@pytest.mark.parametrize(
    "cas, ok",
    [
        ("7727-37-9", True),
        ("67-64-1", True),
        ("7664-93-9", True),
        ("7732-18-5", True),
        ("7727-37-8", False),
        ("67-64-2", False),
        ("457-32-0", False),
    ],
)
def test_cas_check_digit(cas, ok):
    assert cas_check_digit_ok(cas) is ok


def test_argument_models_strip_whitespace():
    assert LookupProductArgs(name="  Stickstoff  ").name == "Stickstoff"
    assert FindByCasArgs(cas=" 7727-37-9 ").cas == "7727-37-9"


# --- access groups -------------------------------------------------------------------------------


def test_a_record_outside_the_callers_groups_is_denied_with_no_data(service):
    reply = service.call("find_by_cas", {"cas": "7664-93-9"})
    assert reply.is_error and reply.status == "access_denied" and reply.structured is None
    body = reply_json(reply)
    assert body["error"] == "access_denied"
    assert (
        "'ehs'" in body["message"] and "Do not try to get this data another way" in body["message"]
    )
    for leak in (RESTRICTED, "Sulfuric", "UN1830", "H314"):
        assert leak not in reply.text


def test_lookup_by_name_is_denied_too(service):
    assert service.call("lookup_product", {"name": "sulfuric acid"}).status == "access_denied"


def test_a_mixed_result_shows_the_allowed_records_and_counts_the_withheld(service):
    reply = service.call("find_by_cas", {"cas": "67-63-0"})
    assert not reply.is_error
    body = reply_json(reply)
    assert [r["doc_id"] for r in body["records"]] == ["D904"]
    assert body["withheld"] == 1 and body["withheld_groups"] == ["ehs"]
    assert "access to it was denied" in body["message"]
    assert RESTRICTED not in reply.text and "Sulfuric" not in reply.text
    assert reply.structured == body


def test_a_caller_started_with_the_group_sees_the_record(database):
    service = RegistryService.open(TEST_CONFIG, database, ["public", "ehs"])
    try:
        body = reply_json(service.call("find_by_cas", {"cas": "7664-93-9"}))
    finally:
        service.close()
    assert [r["doc_id"] for r in body["records"]] == [RESTRICTED] and body["withheld"] == 0
    assert body["records"][0]["access_group"] == "ehs"


def test_an_unknown_caller_group_is_refused_at_start(database):
    with pytest.raises(ValueError, match="unknown access groups"):
        RegistryService.open(TEST_CONFIG, database, ["admin"])


def test_config_checks_the_groups():
    base = CONFIG.registry.model_dump()
    with pytest.raises(ValidationError, match="both default and restricted"):
        RegistrySettings.model_validate(base | {"restricted": {"public": ["D054"]}})
    with pytest.raises(ValidationError, match="is in"):
        RegistrySettings.model_validate(base | {"restricted": {"ehs": ["D054"], "hr": ["D054"]}})
    with pytest.raises(ValidationError, match="unknown groups"):
        Config.model_validate(
            CONFIG.model_dump() | {"registry": base | {"caller_groups": ["admin"]}}
        )


# --- results and matching ------------------------------------------------------------------------


def test_a_record_holds_the_extracted_fields(service):
    body = reply_json(service.call("lookup_product", {"name": "Stickstoff"}))
    (record,) = body["records"]
    assert record["doc_id"] == "D901" and record["access_group"] == "public"
    assert record["un_number"] == "UN1066" and record["language"] == "de"
    assert record["components"] == [
        {
            "name": "Stickstoff",
            "cas_number": "7727-37-9",
            "concentration": {"min": 99.5, "max": None, "unit": "percent"},
        }
    ]
    assert record["hazard_statements"] == [{"code": "H280", "text": "Enthält Gas unter Druck"}]
    assert body["more"] is False and body["withheld"] == 0
    visor = reply_json(service.call("lookup_product", {"name": "visor cleaner"}))["records"][0]
    assert visor["flash_point"] == {"min": 65.0, "max": None, "unit": "celsius"}


@pytest.mark.parametrize(
    "name, expected",
    [
        ("stickstoff", ["D901"]),
        ("STICKSTOFF verdichtet", ["D901"]),
        ("verdichtet Stickstoff", ["D901"]),
        ("Linde Stickstoff, verdichtet", ["D901"]),  # extra brand word, the whole name is in it
        ("Stickstoff flüssig", []),
        ("Antifreeze Coolant Plus", ["D907", "D906"]),  # the exact name first
        ("antifreeze", ["D906", "D907"]),
        ("unobtainium", []),
    ],
)
def test_lookup_matches_the_words_of_the_name(service, name, expected):
    body = reply_json(service.call("lookup_product", {"name": name}))
    assert [r["doc_id"] for r in body["records"]] == expected


def test_no_match_says_the_registry_has_no_record(service):
    body = reply_json(service.call("lookup_product", {"name": "unobtainium"}))
    assert "has no record" in body["message"]


def test_more_is_set_when_matches_exceed_max_results(database):
    service = RegistryService.open(config_with(max_results=1), database)
    try:
        body = reply_json(service.call("find_by_cas", {"cas": "7727-37-9"}))
    finally:
        service.close()
    assert [r["doc_id"] for r in body["records"]] == ["D901"] and body["more"] is True


def test_tools_use_the_description_files(service):
    tools = {tool.name: tool for tool in service.tools()}
    assert set(tools) == {"lookup_product", "find_by_cas"}
    assert tools["find_by_cas"].description.version == "v1"
    schema = tools["find_by_cas"].parameters()
    assert schema["additionalProperties"] is False and schema["required"] == ["cas"]
    assert "7727-37-9" in schema["properties"]["cas"]["description"]


# --- over MCP ------------------------------------------------------------------------------------


def text_of(result) -> str:
    return "".join(c.text for c in result.content if c.type == "text")


def test_the_server_in_process_lists_and_calls_the_tools(service):
    async def scenario():
        async with Client(build_server(service)) as client:
            listed = (await client.list_tools()).tools
            ok = await client.call_tool("lookup_product", {"name": "stickstoff"})
            denied = await client.call_tool("find_by_cas", {"cas": "7664-93-9"})
            invalid = await client.call_tool("find_by_cas", {"cas": "7727-37-8"})
            return listed, ok, denied, invalid

    listed, ok, denied, invalid = anyio.run(scenario)
    assert [t.name for t in listed] == ["lookup_product", "find_by_cas"]
    assert all(t.annotations.read_only_hint and not t.annotations.destructive_hint for t in listed)
    assert listed[0].input_schema == service.tools()[0].parameters()
    assert listed[0].description == service.descriptions["lookup_product"].description
    assert not ok.is_error and ok.structured_content["records"][0]["doc_id"] == "D901"
    assert denied.is_error and json.loads(text_of(denied))["error"] == "access_denied"
    assert invalid.is_error and json.loads(text_of(invalid))["error"] == "invalid_arguments"


def stdio(database: Path, groups: str | None = None) -> StdioServerParameters:
    args = ["-m", "factory_docs.registry_server", "--database", str(database)]
    return StdioServerParameters(
        command=sys.executable, args=args + (["--groups", groups] if groups else [])
    )


def test_the_server_over_stdio_as_a_client_starts_it(database):
    async def scenario(groups):
        async with Client(stdio(database, groups)) as client:
            names = [t.name for t in (await client.list_tools()).tools]
            result = await client.call_tool("find_by_cas", {"cas": "7664-93-9"})
            return names, result

    names, denied = anyio.run(scenario, None)
    assert names == ["lookup_product", "find_by_cas"]
    assert denied.is_error and json.loads(text_of(denied))["error"] == "access_denied"
    _, allowed = anyio.run(scenario, "public,ehs")
    assert not allowed.is_error and allowed.structured_content["records"][0]["doc_id"] == RESTRICTED

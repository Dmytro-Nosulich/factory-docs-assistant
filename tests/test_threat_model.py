"""The README threat model (S4-14): each claim links to a test that exists, and the tool table
names exactly the service's tools with their two privilege flags.

- The claims sit between `<!-- threat-model -->` and `<!-- /threat-model -->` in README.md. The
  residual risks after the end marker are not claims, so they need no test.
- A claim links to a test as [`test_name`](tests/test_file.py). The name must be a `def` or
  `async def` in that file (tests/test_readme.py checks that the file exists).
- Every body row of a table with a "Tests" column has a link in that column, and every bullet
  has a link.
- The tool table is checked against the registry a real `/v1/ask` request builds: a scripted
  model, the real MCP registry server over stdio (a tiny registry), no network.
"""

import re

from fastapi.testclient import TestClient
from registry_helpers import build_test_registry

import factory_docs.agent_request as agent_request
from factory_docs.mcp_client import McpConnection, server_parameters
from tests.agent_helpers import ScriptedClient, text_turn
from tests.test_readme import README, ROOT
from tests.test_service import DEMO, build

START, END = "<!-- threat-model -->", "<!-- /threat-model -->"
TEST_LINK = re.compile(r"\[`(test_\w+)`\]\((tests/[\w/]+\.py)\)")


def section() -> str:
    text = README.read_text(encoding="utf-8")
    assert text.count(START) == 1 and text.count(END) == 1
    return text.split(START)[1].split(END)[0]


def defined_tests(path: str) -> set[str]:
    source = (ROOT / path).read_text(encoding="utf-8")
    return set(re.findall(r"^(?:async )?def (test_\w+)\(", source, flags=re.M))


def cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


def tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    """Each Markdown table as (header cells, body rows); the separator row is dropped. A `|` in
    a cell would split it, so the section keeps them out."""
    out, block = [], []
    for line in [*text.splitlines(), ""]:
        if line.startswith("|"):
            block.append(line)
        elif block:
            out.append((cells(block[0]), [cells(r) for r in block[2:]]))
            block = []
    return out


def test_every_linked_test_exists():
    links = TEST_LINK.findall(section())
    assert len(links) > 30
    missing = sorted({f"{f}::{n}" for n, f in links if n not in defined_tests(f)})
    assert missing == []


def test_every_claim_row_and_bullet_links_a_test():
    text = section()
    checked = []
    for header, rows in tables(text):
        if "Tests" not in header:
            continue
        column = header.index("Tests")
        for row in rows:
            assert len(row) == len(header), row[0]
            checked.append((row[0], row[column]))
    bullets = [line for line in text.splitlines() if line.startswith("- ")]
    checked += [(line[:60], line) for line in bullets]
    assert len(checked) > 15
    assert [name for name, text in checked if not TEST_LINK.search(text)] == []


def readme_tools() -> dict[str, tuple[bool, bool]]:
    """The tool table: name -> (side effect, document data), from the yes/no cells."""
    [(header, rows)] = [t for t in tables(section()) if t[0][0] == "Tool"]
    side, data = header.index("Side effect"), header.index("Document data")
    flags = {}
    for row in rows:
        assert {row[side], row[data]} <= {"yes", "no"}, row[0]
        flags[row[0].strip("`")] = (row[side] == "yes", row[data] == "yes")
    return flags


def test_the_tool_table_names_the_service_tools_with_their_flags(tmp_path, monkeypatch):
    database = build_test_registry(tmp_path)

    def connect(config, groups):
        return McpConnection(server_parameters(groups, database), timeout_s=10)

    built = {}
    real = agent_request.agent_registry

    def spy(*args, **kwargs):
        registry = real(*args, **kwargs)
        built.update(registry.tools)
        return registry

    monkeypatch.setattr(agent_request, "agent_registry", spy)
    client = ScriptedClient([text_turn("Hello.")])
    response = TestClient(build(tmp_path, client, connect=connect)).post(
        "/v1/ask", json={"question": "Hi"}, headers=DEMO
    )
    assert response.status_code == 200
    service = {name: (t.side_effect, t.untrusted_output) for name, t in built.items()}
    assert set(service) == {
        "search_corpus",
        "read_chunk",
        "create_review_ticket",
        "remember_fact",
        "lookup_product",
        "find_by_cas",
    }
    assert readme_tools() == service


def test_the_table_parser_reads_cells_and_drops_the_separator():
    text = "| A | Tests |\n|---|---|\n| x | [`test_y`](tests/t.py) |\n\n- a bullet\n"
    assert tables(text) == [(["A", "Tests"], [["x", "[`test_y`](tests/t.py)"]])]

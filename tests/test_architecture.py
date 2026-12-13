"""The README layer diagram (S4-19): it names modules and containers that exist, in six layers.

- The diagram is the one ```mermaid block between `<!-- architecture -->` and
  `<!-- /architecture -->` in README.md.
- A module is a `*.py` path relative to `src/factory_docs/`. Every module of
  `factory_docs/service/` must be in the diagram, so a new service module cannot be left out.
- A container is `container: <name>` in a label and must be a service in compose.yaml (read as
  text, as tests/test_docker.py does).
- Mermaid draws an unknown line or a misspelled node ID without an error, so every line must
  be one of the few forms below, and every edge must join two declared nodes.
"""

import re

from tests.test_docker import service
from tests.test_readme import README, ROOT

START, END = "<!-- architecture -->", "<!-- /architecture -->"
PACKAGE = ROOT / "src" / "factory_docs"
LAYERS = {"gateway", "retrieval", "reasoning", "memory", "failover", "observability"}

HEADER = re.compile(r"^flowchart (TB|LR)$")
SUBGRAPH = re.compile(r'^subgraph (\w+)\["([^"]+)"\]$')
# id["label"], id(["label"]) (stadium) or id[("label")] (cylinder)
NODE = re.compile(r'^(\w+)(\["|\(\["|\[\(")([^"]+)("\]|"\]\)|"\)\])$')
EDGE = re.compile(r'^(\w+) (-->|-\.->)(?:\|"([^"]+)"\|)? (\w+)$')
MODULE = re.compile(r"\b([\w/]+\.py)\b")
CONTAINER = re.compile(r"container: ([\w-]+)")


def diagram(text: str | None = None) -> str:
    text = README.read_text(encoding="utf-8") if text is None else text
    assert text.count(START) == 1 and text.count(END) == 1
    inside = text.split(START)[1].split(END)[0]
    blocks = re.findall(r"^```mermaid\n(.*?)^```$", inside, flags=re.M | re.S)
    assert len(blocks) == 1
    return blocks[0]


def parse(block: str) -> tuple[dict[str, str], dict[str, str], list[tuple[str, str]]]:
    """(node ID -> label, node ID -> layer, edges). Fails on a line of any other form, on a
    node declared twice, and on a node outside every layer."""
    labels, layer_of, edges = {}, {}, []
    layer = None
    for raw in block.splitlines():
        line = raw.strip()
        if not line or HEADER.match(line):
            continue
        if m := SUBGRAPH.match(line):
            assert layer is None, f"nested subgraph: {line}"
            layer = m.group(1)
        elif line == "end":
            assert layer is not None, "end without subgraph"
            layer = None
        elif m := NODE.match(line):
            node, label = m.group(1), m.group(3)
            assert node not in labels, f"node declared twice: {node}"
            labels[node] = label
            if layer is not None:
                layer_of[node] = layer
        elif m := EDGE.match(line):
            edges.append((m.group(1), m.group(4)))
        else:
            raise AssertionError(f"unknown diagram line: {line}")
    assert layer is None, "subgraph without end"
    return labels, layer_of, edges


def layers(block: str) -> set[str]:
    return set(re.findall(r"^\s*subgraph (\w+)\[", block, flags=re.M))


def modules(labels: dict[str, str]) -> dict[str, list[str]]:
    """Module path -> the IDs of the nodes that name it."""
    out: dict[str, list[str]] = {}
    for node, label in labels.items():
        for path in MODULE.findall(label):
            out.setdefault(path, []).append(node)
    return out


def test_one_mermaid_block_between_the_markers():
    assert diagram().startswith("flowchart TB\n")


def test_the_six_layers_are_subgraphs():
    assert layers(diagram()) == LAYERS


def test_every_line_parses_and_every_edge_joins_declared_nodes():
    labels, _, edges = parse(diagram())
    assert len(labels) > 30 and len(edges) > 30
    unknown = sorted({n for edge in edges for n in edge} - set(labels))
    assert unknown == []
    unused = sorted(set(labels) - {n for edge in edges for n in edge})
    assert unused == []


def test_every_node_but_the_client_is_in_a_layer():
    labels, layer_of, _ = parse(diagram())
    assert sorted(set(labels) - set(layer_of)) == ["client"]


def test_every_named_module_exists():
    named = modules(parse(diagram())[0])
    assert len(named) >= 25
    assert sorted(p for p in named if not (PACKAGE / p).is_file()) == []


def test_each_module_is_one_node():
    named = modules(parse(diagram())[0])
    assert {p: n for p, n in named.items() if len(n) > 1} == {}


def test_every_service_module_is_in_the_diagram():
    service = {
        f"service/{p.name}" for p in (PACKAGE / "service").glob("*.py") if p.name != "__init__.py"
    }
    assert len(service) >= 10
    assert sorted(service - set(modules(parse(diagram())[0]))) == []


def test_named_containers_exist_in_compose():
    labels = parse(diagram())[0]
    named = {c for label in labels.values() for c in CONTAINER.findall(label)}
    assert named == {"qdrant", "redis", "prometheus", "alertmanager", "alert-receiver"}
    for name in named:
        service(name)  # fails when compose.yaml has no such service


def test_the_parser_reads_layers_nodes_and_edges():
    block = """flowchart TB
    a(["Client"])
    subgraph one["One"]
        b["x.py<br>role"]
        c[("container: redis")]
    end
    a -->|"1 ask"| b
    b -.-> c
"""
    labels, layer_of, edges = parse(block)
    assert labels == {"a": "Client", "b": "x.py<br>role", "c": "container: redis"}
    assert layer_of == {"b": "one", "c": "one"}
    assert edges == [("a", "b"), ("b", "c")]
    assert layers(block) == {"one"}
    assert modules(labels) == {"x.py": ["b"]}


def test_the_parser_refuses_a_line_mermaid_would_draw_silently():
    for bad in ["a --> b c", "a[label]", "subgraph x", "a ==> b"]:
        try:
            parse(f"flowchart TB\n{bad}\n")
        except AssertionError:
            continue
        raise AssertionError(f"parsed: {bad}")


def test_diagram_reads_only_the_block_between_the_markers():
    text = f"x\n{START}\n```mermaid\nflowchart TB\n```\n{END}\n```mermaid\nother\n```\n"
    assert diagram(text) == "flowchart TB\n"

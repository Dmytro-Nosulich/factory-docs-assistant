"""The corpus tools (S3-03): search_corpus and read_chunk through the registry, on an in-memory
index with the fake embedder and reranker of the index tests; no models, no model calls."""

import csv
import json
import time
from itertools import islice
from typing import get_args

import anyio
import pytest
from index_helpers import HashEmbedder, build, make_chunk
from pydantic import ValidationError
from qdrant_client import QdrantClient
from test_index import FakeReranker

from factory_docs.answer import context_tokens
from factory_docs.chunking import Chunk
from factory_docs.config import ROOT, load_config
from factory_docs.corpus_tools import (
    DocType,
    Language,
    ReadChunkArgs,
    ReadChunkResult,
    SearchCorpusArgs,
    corpus_registry,
    corpus_tools,
)
from factory_docs.faults import parse_faults
from factory_docs.models import ToolCall
from factory_docs.retriever import Retriever
from factory_docs.tools import ToolRegistry

# (chunk ID, text, fields); D901 has three chunks in order, D903 supersedes D902
CHUNKS = [
    ("D901-s-0000", "Solvent A. Section 1 identification.", {}),
    ("D901-s-0001", "Solvent A flash point 23 °C closed cup.", {"index": 1}),
    ("D901-s-0002", "Solvent A storage: keep cool.", {"index": 2}),
    (
        "D902-s-0000",
        "Rule 7 old: inspect hoses every 12 months.",
        {"version_or_date": "2019-01-01", "doc_type": "regulation_guideline"},
    ),
    (
        "D903-s-0000",
        "Rule 7 new: inspect hoses every 6 months.",
        {"version_or_date": "2024-01-01", "supersedes": "D902", "doc_type": "regulation_guideline"},
    ),
    ("D904-s-0000", "Lösungsmittel B Flammpunkt 40 °C.", {"language": "de"}),
]


@pytest.fixture
def base() -> Chunk:
    with (ROOT / "data" / "chunks" / "chunks.jsonl").open(encoding="utf-8") as f:
        return Chunk.model_validate_json(next(islice(f, 1)))


@pytest.fixture
def client(base):
    client = QdrantClient(":memory:")
    chunks = [
        make_chunk(
            base,
            chunk_id,
            text,
            doc_id=chunk_id[:4],
            **{"index": 0, "language": "en", "doc_type": "sds", "supersedes": None} | fields,
        )
        for chunk_id, text, fields in CHUNKS
    ]
    build(client, "structure", chunks)
    yield client
    client.close()


def with_settings(config, **changes):
    """A copy of the repo config with some [answer] or [tools] values changed."""
    update = {}
    for table, values in changes.items():
        update[table] = getattr(config, table).model_copy(update=values)
    return config.model_copy(update=update)


def registry_for(client, config=None, reranker=None, faults=""):
    config = config or load_config()
    retriever = Retriever(config, client, "structure", HashEmbedder(), reranker)
    return corpus_registry(config, retriever, parse_faults(faults))


async def run(registry, name: str, **arguments) -> tuple[str, dict]:
    result = await registry.run(ToolCall(id="c1", name=name, arguments=json.dumps(arguments)))
    return result.status, json.loads(result.content)


# --- the repo's description files and enums ---


def test_repo_description_files_match_the_argument_models():
    tools = corpus_tools(load_config(), retriever=None)  # handlers are not called
    assert [t.name for t in tools] == ["search_corpus", "read_chunk"]
    assert [t.description.version for t in tools] == ["v2", "v1"]  # search_corpus v2: S3-10
    for tool in tools:
        assert tool.spec()["function"]["parameters"]["additionalProperties"] is False


def test_doc_types_and_languages_are_those_of_the_indexed_documents():
    with (ROOT / "data" / "manifest.csv").open(encoding="utf-8") as f:
        rows = [row for row in csv.DictReader(f) if row["in_rag_index"] == "yes"]
    assert set(get_args(DocType)) == {row["doc_type"] for row in rows}
    assert set(get_args(Language)) == {lang for row in rows for lang in row["language"].split("/")}


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "   "},
        {"query": "x" * 501},
        {"query": "x", "doc_types": ["invoice"]},
        {"query": "x", "languages": ["english"]},
        {"query": "x", "since": "2024-02-01", "until": "2024-01-01"},
        {"query": "x", "since": "last year"},
    ],
)
def test_search_arguments_are_checked(arguments):
    with pytest.raises(ValueError):
        SearchCorpusArgs.model_validate(arguments)


@pytest.mark.parametrize("chunk_id", ["D001-f-0007", "D001-s-7", "../etc/passwd", ""])
def test_only_structure_chunk_ids_are_accepted(chunk_id):
    with pytest.raises(ValueError):
        ReadChunkArgs.model_validate({"chunk_id": chunk_id})


def test_search_arguments_become_the_stage_2_filter():
    args = SearchCorpusArgs.model_validate(
        {
            "query": " flash point ",
            "doc_types": ["sds", "sds"],
            "languages": ["de"],
            "since": "2020-01-01",
            "latest_only": True,
        }
    )
    assert args.query == "flash point"
    assert args.search_filter().describe() == (
        "type sds, language de, since 2020-01-01, latest versions only"
    )


# --- search_corpus ---


@pytest.mark.anyio
async def test_search_returns_hits_with_where_they_come_from(client):
    with registry_for(client, reranker=FakeReranker({"flash point": 3.0})) as registry:
        status, result = await run(registry, "search_corpus", query="Solvent A flash point")
    assert status == "ok"
    top = result["hits"][0]
    assert top["chunk_id"] == "D901-s-0001" and top["score"] == 3.0
    assert set(top) == {
        "chunk_id",
        "doc_id",
        "title",
        "section",
        "pages",
        "date",
        "supersedes",
        "superseded_by",
        "language",
        "score",
        "text",
    }
    assert top["text"] == "Solvent A flash point 23 °C closed cup."
    assert result["filter"] == "none" and result["left_out"] == 0
    assert result["best_score"] == 3.0
    assert result["threshold"] == load_config().answer.min_rerank_score
    assert result["weak_match"] is False


@pytest.mark.anyio
async def test_a_weak_best_hit_is_flagged_but_still_returned(client):
    with registry_for(client, reranker=FakeReranker(default=-5.0)) as registry:
        status, result = await run(registry, "search_corpus", query="welding helmet")
    assert status == "ok"
    assert result["hits"] and result["best_score"] == -5.0
    assert result["weak_match"] is True


@pytest.mark.anyio
async def test_without_a_reranker_there_is_no_threshold(client):
    with registry_for(client) as registry:
        _, result = await run(registry, "search_corpus", query="flash point")
    assert result["threshold"] is None and result["weak_match"] is False


@pytest.mark.anyio
async def test_filters_reach_the_search(client):
    with registry_for(client, reranker=FakeReranker()) as registry:
        _, german = await run(registry, "search_corpus", query="Flammpunkt", languages=["de"])
        _, latest = await run(
            registry,
            "search_corpus",
            query="Rule 7 inspect hoses",
            doc_types=["regulation_guideline"],
            latest_only=True,
        )
        _, nothing = await run(registry, "search_corpus", query="x", doc_types=["certificate"])
    assert [h["doc_id"] for h in german["hits"]] == ["D904"]
    assert german["filter"] == "language de"
    assert [h["doc_id"] for h in latest["hits"]] == ["D903"]
    assert latest["hits"][0]["supersedes"] == "D902"
    assert nothing["hits"] == [] and nothing["best_score"] is None
    assert nothing["weak_match"] is False


@pytest.mark.anyio
async def test_every_chunk_names_the_newer_version_that_replaces_it(client):
    # S3-10: D903 supersedes D902, so a D902 hit says so even without D903 among the hits
    with registry_for(client, reranker=FakeReranker()) as registry:
        _, both = await run(registry, "search_corpus", query="Rule 7 inspect hoses")
        _, old_only = await run(
            registry,
            "search_corpus",
            query="Rule 7 old",
            doc_types=["regulation_guideline"],
            until="2020-01-01",
        )
        _, neighbours = await run(registry, "read_chunk", chunk_id="D902-s-0000")
    versions = {h["doc_id"]: (h["supersedes"], h["superseded_by"]) for h in both["hits"]}
    assert versions["D902"] == (None, "D903")
    assert versions["D903"] == ("D902", None)
    assert versions["D901"] == (None, None)
    assert [(h["doc_id"], h["superseded_by"]) for h in old_only["hits"]] == [("D902", "D903")]
    assert [c["superseded_by"] for c in neighbours["chunks"]] == ["D903"]


@pytest.mark.anyio
async def test_a_chunk_view_without_superseded_by_fails_the_response_check(client):
    with registry_for(client) as registry:
        _, result = await run(registry, "read_chunk", chunk_id="D903-s-0000")
    del result["chunks"][0]["superseded_by"]
    with pytest.raises(ValidationError, match="superseded_by"):
        ReadChunkResult.model_validate(result)


@pytest.mark.anyio
async def test_hits_are_cut_to_the_answer_token_budget(client, base):
    long_client = QdrantClient(":memory:")
    chunks = [
        make_chunk(
            base, f"D90{i}-s-0000", f"Flash point chunk {i}. " + "x" * 1400, doc_id=f"D90{i}"
        )
        for i in range(1, 6)
    ]
    build(long_client, "structure", chunks)
    config = load_config()
    small = with_settings(config, answer={"max_context_tokens": 800})
    try:
        with registry_for(long_client, small, FakeReranker()) as registry:
            _, result = await run(registry, "search_corpus", query="flash point")
    finally:
        long_client.close()
    sent = [c for c in chunks if c.chunk_id in {h["chunk_id"] for h in result["hits"]}]
    assert 0 < len(sent) < 5
    assert len(sent) + result["left_out"] == 5
    assert context_tokens(sent) <= 800


# --- read_chunk ---


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("chunk_id", "expected"),
    [
        ("D901-s-0001", ["D901-s-0000", "D901-s-0001", "D901-s-0002"]),
        ("D901-s-0000", ["D901-s-0000", "D901-s-0001"]),
        ("D901-s-0002", ["D901-s-0001", "D901-s-0002"]),
        ("D904-s-0000", ["D904-s-0000"]),  # a one-chunk document
    ],
)
async def test_read_chunk_adds_its_neighbours_in_document_order(client, chunk_id, expected):
    with registry_for(client) as registry:
        status, result = await run(registry, "read_chunk", chunk_id=chunk_id)
    assert status == "ok"
    assert result["chunk_id"] == chunk_id
    assert [c["chunk_id"] for c in result["chunks"]] == expected
    assert "score" not in result["chunks"][0]


@pytest.mark.anyio
async def test_read_chunk_without_neighbours(client):
    config = with_settings(load_config(), tools={"neighbours": 0})
    with registry_for(client, config) as registry:
        _, result = await run(registry, "read_chunk", chunk_id="D901-s-0001")
    assert [c["chunk_id"] for c in result["chunks"]] == ["D901-s-0001"]


@pytest.mark.anyio
async def test_an_unknown_chunk_id_tells_the_model_where_ids_come_from(client):
    with registry_for(client) as registry:
        status, result = await run(registry, "read_chunk", chunk_id="D901-s-0099")
    assert status == "tool_error"
    assert result["message"] == (
        "there is no chunk D901-s-0099. Use a chunk_id from a search_corpus result, "
        "or search again."
    )


@pytest.mark.anyio
async def test_a_fixed_chunk_id_is_an_invalid_argument(client):
    with registry_for(client) as registry:
        status, result = await run(registry, "read_chunk", chunk_id="D901-f-0001")
    assert status == "invalid_arguments"
    assert "chunk_id: String should match pattern" in result["message"]


# --- faults (S3-05) ---


def test_the_corpus_tools_are_safe_and_retried_as_configured(client):
    config = load_config()
    with registry_for(client) as registry:
        assert all(tool.safe for tool in registry.tools.values())
        assert registry.max_retries == config.tools.max_retries == 2
        assert registry.backoff_s == config.tools.backoff_s


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "arguments", "where"),
    [
        ("search_corpus", {"query": "flash point"}, "hits.0"),
        ("read_chunk", {"chunk_id": "D901-s-0001"}, "chunks.0"),
    ],
)
async def test_a_changed_format_of_a_corpus_tool_is_a_bad_response(client, name, arguments, where):
    with registry_for(client, faults="schema") as registry:
        status, result = await run(registry, name, **arguments)
    assert status == "bad_response"
    assert f"{where}.doc_id: Field required" in result["message"]
    assert f"{where}.text: Field required" in result["message"]
    assert f"{where}.document_id: Extra inputs are not permitted" in result["message"]


# --- access groups (S3-08) ---


def hidden_registry(client, hidden):
    config = load_config()
    retriever = Retriever(config, client, "structure", HashEmbedder(), None)
    tools = corpus_tools(config, retriever, hidden)
    return ToolRegistry(tools, timeout_s=10)


@pytest.mark.anyio
async def test_a_hidden_document_is_left_out_of_the_search_without_being_named(client):
    with hidden_registry(client, {"D901": "ehs"}) as registry:
        status, result = await run(registry, "search_corpus", query="Solvent A flash point")
    assert status == "ok"
    assert result["hits"] and all(hit["doc_id"] != "D901" for hit in result["hits"])
    assert "D901" not in json.dumps(result) and result["filter"] == "none"
    with hidden_registry(client, {}) as registry:
        _, visible = await run(registry, "search_corpus", query="Solvent A flash point")
    assert "D901" in {hit["doc_id"] for hit in visible["hits"]}


@pytest.mark.anyio
async def test_read_chunk_of_a_hidden_document_is_denied_with_no_text(client):
    with hidden_registry(client, {"D901": "ehs"}) as registry:
        result = await registry.run(ToolCall("c1", "read_chunk", '{"chunk_id": "D901-s-0001"}'))
        status, other = await run(registry, "read_chunk", chunk_id="D904-s-0000")
    message = json.loads(result.content)["message"]
    assert result.status == "access_denied" and "'ehs'" in message
    assert "flash point" not in result.content and len(result.attempts) == 1
    assert status == "ok" and other["chunks"][0]["doc_id"] == "D904"


def test_the_agent_hides_the_restricted_documents_of_groups_the_caller_lacks():
    registry = load_config().registry.model_copy(update={"restricted": {"ehs": ["D054", "D064"]}})
    assert registry.hidden_docs(["public"]) == {"D054": "ehs", "D064": "ehs"}
    assert registry.hidden_docs(["public", "ehs"]) == {}


# --- untrusted data (S3-09) ---


@pytest.mark.anyio
async def test_corpus_results_are_document_data_and_go_to_the_model_wrapped(client):
    with registry_for(client, reranker=FakeReranker({"flash point": 3.0})) as registry:
        hit = await registry.run(
            ToolCall(id="c1", name="search_corpus", arguments='{"query": "x"}')
        )
        read = await registry.run(
            ToolCall(id="c2", name="read_chunk", arguments='{"chunk_id": "D901-s-0001"}')
        )
    for result in (hit, read):
        assert result.status == "ok" and result.untrusted
        assert result.message()["content"].startswith(f"Document data from {result.name}.")
        assert json.loads(result.content)  # the raw JSON stays in the result for the trace


# --- one retriever, many requests (S4-04) ---


@pytest.mark.anyio
async def test_two_requests_never_search_one_retriever_at_the_same_time(client):
    """Each request has its own registry and worker thread, so two searches can run at once;
    the retriever's lock lets only one of them use the local store and the models."""
    config = load_config()
    retriever = Retriever(config, client, "structure", HashEmbedder(), None)
    real, inside, overlaps = retriever.search, [], []

    def search(query, search_filter):
        inside.append(query)
        overlaps.append(len(inside))
        time.sleep(0.1)
        inside.remove(query)
        return real(query, search_filter)

    retriever.search = search
    statuses = []

    async def ask(query: str) -> None:
        with corpus_registry(config, retriever) as registry:
            statuses.append((await run(registry, "search_corpus", query=query))[0])

    async with anyio.create_task_group() as group:
        group.start_soon(ask, "flash point")
        group.start_soon(ask, "welding helmet")
    assert statuses == ["ok", "ok"]
    assert overlaps == [1, 1]

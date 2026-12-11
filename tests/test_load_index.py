"""Copying the local index into a Qdrant server (S4-11, decision 34), with two in-memory stores
standing in for the local folder and the server."""

from itertools import islice

import pytest
from index_helpers import HashEmbedder, build, make_chunk
from qdrant_client import QdrantClient

from factory_docs.chunking import Chunk
from factory_docs.config import ROOT, load_config
from factory_docs.index import NO_FILTER, alias_target, load_collection, search
from factory_docs.retriever import check_collection

TEXTS = {
    "X-01": "Flash point 243 degrees, open cup.",
    "X-02": "UN 1006 argon compressed.",
    "X-03": "Store in a cool place.",
    "X-04": "Wear nitrile gloves.",
    "X-05": "Keep away from heat.",
}


def chunks(texts: dict[str, str]) -> list[Chunk]:
    with (ROOT / "data" / "chunks" / "chunks.jsonl").open(encoding="utf-8") as f:
        base = Chunk.model_validate_json(next(islice(f, 1)))
    return [make_chunk(base, f"{i}-s-0000", text) for i, text in texts.items()]


@pytest.fixture
def stores():
    local, server = QdrantClient(":memory:"), QdrantClient(":memory:")
    build(local, "structure", chunks(TEXTS))
    yield local, server
    local.close()
    server.close()


def ids(client, name):
    points, _ = client.scroll(name, limit=100)
    return sorted(str(p.id) for p in points)


def test_a_copy_searches_like_the_local_store(stores):
    local, server = stores
    assert load_collection(local, server, "structure", "b1", 5, batch=2) == "copied"
    assert alias_target(server, "structure") == "structure-b1"
    check_collection(server, "structure")  # BM25 vectors and filter fields came along
    params = server.get_collection("structure").config.params
    assert params == local.get_collection("structure").config.params  # the IDF modifier too
    assert ids(server, "structure") == ids(local, "structure")


@pytest.mark.parametrize("mode", ["vector", "bm25", "hybrid"])
def test_every_search_mode_returns_the_same_hits_from_the_copy(stores, mode):
    local, server = stores
    load_collection(local, server, "structure", "b1", 5)
    settings = load_config().search
    embedder = HashEmbedder()

    def hits(client):
        found = search(
            client, "structure", "argon UN number", embedder, 3, settings, mode, NO_FILTER
        )
        return [(h.chunk.chunk_id, round(h.score, 6)) for h in found]

    assert hits(local) and hits(server) == hits(local)


def test_a_second_load_of_the_same_build_is_skipped(stores):
    local, server = stores
    load_collection(local, server, "structure", "b1", 5)
    assert load_collection(local, server, "structure", "b1", 5) == "current"
    assert [c.name for c in server.get_collections().collections] == ["structure-b1"]


def test_a_new_build_moves_the_alias_and_drops_the_old_copy(stores):
    local, server = stores
    load_collection(local, server, "structure", "b1", 5)
    build(local, "structure", chunks(dict(islice(TEXTS.items(), 3))))
    assert load_collection(local, server, "structure", "b2", 3) == "copied"
    assert alias_target(server, "structure") == "structure-b2"
    assert server.count("structure", exact=True).count == 3
    assert [c.name for c in server.get_collections().collections] == ["structure-b2"]


def test_a_half_filled_copy_is_reloaded(stores):
    """A copy cut off half-way (the alias names it, the count is short) is copied again."""
    local, server = stores
    load_collection(local, server, "structure", "b1", 5)
    server.delete("structure-b1", points_selector=[ids(server, "structure")[0]])
    assert load_collection(local, server, "structure", "b1", 5) == "copied"
    assert server.count("structure", exact=True).count == 5


def test_a_count_that_differs_from_the_build_record_keeps_the_old_alias(stores):
    local, server = stores
    load_collection(local, server, "structure", "b1", 5)
    with pytest.raises(ValueError, match="5 points copied, 6 in the build record"):
        load_collection(local, server, "structure", "b2", 6)
    assert alias_target(server, "structure") == "structure-b1"
    assert server.count("structure", exact=True).count == 5


def test_a_plain_collection_with_the_alias_name_is_replaced(stores):
    """A server filled some other way (a collection called `structure`) gets the alias."""
    local, server = stores
    build(server, "structure", chunks({"X-09": "Something else."}))
    assert load_collection(local, server, "structure", "b1", 5) == "copied"
    assert alias_target(server, "structure") == "structure-b1"
    assert [c.name for c in server.get_collections().collections] == ["structure-b1"]

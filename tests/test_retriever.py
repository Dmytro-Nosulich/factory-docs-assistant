"""The shared retriever (S2-14) searches like `make search` and reports how, on an in-memory
index with the fake embedder and reranker of the index tests."""

from itertools import islice

import pytest
from index_helpers import HashEmbedder, build, make_chunk
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import ResponseHandlingException
from test_index import FakeReranker

from factory_docs import retriever as retriever_module
from factory_docs.chunking import Chunk
from factory_docs.config import ROOT, Config, load_config
from factory_docs.index import SearchFilter, search
from factory_docs.retriever import (
    IndexNotReady,
    Retriever,
    check_collection,
    index_url,
    open_retriever,
)

TEXTS = {
    "X-01": "Flash point 243 degrees, open cup.",
    "X-02": "UN 1006 argon compressed.",
    "X-03": "Store in a cool place.",
}


@pytest.fixture
def client():
    with (ROOT / "data" / "chunks" / "chunks.jsonl").open(encoding="utf-8") as f:
        base = Chunk.model_validate_json(next(islice(f, 1)))
    client = QdrantClient(":memory:")
    chunks = [
        make_chunk(base, f"{i}-s-0000", text, doc_id=i[:1] + "9" + i[-2:])
        for i, text in TEXTS.items()
    ]
    build(client, "structure", chunks)
    yield client
    client.close()


def test_retriever_matches_search_with_the_answer_settings(client):
    config = load_config()
    embedder, reranker = HashEmbedder(), FakeReranker({"UN 1006": 5.0})
    retriever = Retriever(config, client, "structure", embedder, reranker)
    hits = retriever.search("UN number of argon")
    expected = search(
        client,
        "structure",
        "UN number of argon",
        embedder,
        config.answer.k,
        config.search,
        config.search.mode,
        reranker=reranker,
        candidates=config.reranking.candidates,
    )
    assert [h.chunk.chunk_id for h in hits] == [h.chunk.chunk_id for h in expected]
    assert hits[0].chunk.text.startswith("UN 1006") and hits[0].score == 5.0
    info = retriever.info(SearchFilter(languages=("de",)))
    assert info == {
        "collection": "structure",
        "mode": config.search.mode,
        "embedding_model": HashEmbedder.model_name,
        "reranker": FakeReranker.model_name,
        "rerank_candidates": config.reranking.candidates,
        "filter": "language de",
    }


def test_index_without_bm25_is_not_ready():
    client = QdrantClient(":memory:")
    client.create_collection(
        "structure",
        vectors_config={"dense": models.VectorParams(size=4, distance=models.Distance.COSINE)},
    )
    with pytest.raises(IndexNotReady, match="no BM25 vectors"):
        check_collection(client, "structure")
    client.close()


def test_index_url_prefers_the_environment_then_the_config(monkeypatch):
    """S4-11: QDRANT_URL wins over [index] url; both empty means the local store."""
    config = load_config()
    monkeypatch.delenv("QDRANT_URL", raising=False)
    assert config.index.url == "" and index_url(config) is None
    server = config.model_copy(
        update={"index": config.index.model_copy(update={"url": "http://localhost:6333"})}
    )
    assert index_url(server) == "http://localhost:6333"
    monkeypatch.setenv("QDRANT_URL", "http://qdrant:6333")
    assert index_url(server) == "http://qdrant:6333"


def test_a_bad_index_url_is_a_config_error():
    config = load_config().model_dump()
    config["index"]["url"] = "qdrant:6333"
    with pytest.raises(ValueError, match="url"):
        Config.model_validate(config)


class DownServer:
    """A QdrantClient whose server does not answer."""

    closed = False

    def get_collection(self, name):
        raise ResponseHandlingException(ConnectionRefusedError("connection refused"))

    def close(self):
        self.closed = True


def test_a_qdrant_server_that_is_down_is_index_not_ready(monkeypatch):
    """The service then starts and /readyz says why (S4-11), as with a missing local store."""
    server = DownServer()
    monkeypatch.setattr(retriever_module, "QdrantClient", lambda url: server)
    with pytest.raises(IndexNotReady, match="http://qdrant:6333.*make load-index"):
        with open_retriever(load_config(), url="http://qdrant:6333"):
            pass
    assert server.closed


def test_a_missing_local_store_is_index_not_ready(tmp_path):
    config = load_config()
    config = config.model_copy(
        update={"index": config.index.model_copy(update={"path": str(tmp_path / "none")})}
    )
    with pytest.raises(IndexNotReady, match="make index"):
        with open_retriever(config):
            pass

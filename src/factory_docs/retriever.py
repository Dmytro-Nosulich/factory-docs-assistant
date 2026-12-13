"""Search the index the way the answer pipeline does, S2-14 (moved out of scripts/ask.py).

`open_retriever` checks that the index is current enough (BM25 vectors from S2-07, filter
fields from S2-08), loads the embedding model and, with `[search] rerank`, the reranker once,
and keeps the Qdrant store open. `make ask` and `make eval-refusal` use it, so the eval sees
the same hits a user gets.

`Retriever.lock` (S4-04): the async agent runs each request's tools on that request's own
worker thread, so several requests could reach one retriever from several threads at once. The
corpus tools hold this lock around every use of the local Qdrant store and the models, so one
search runs at a time, as in stage 3 (the work is CPU-bound anyway). With a Qdrant server
(S4-11) the lock still matters: it guards the embedding and reranker models.

`index_url` (S4-11, decision 34): the service and the worker search a Qdrant server that
`scripts/load_index.py` filled from the local store, so both can run at once (local mode locks
its folder to one process). The CLI and the evals pass no URL and keep the local store.

`Retriever.locked()` (S4-16) takes the lock inside a `search.lock_wait` span, so a request's
trace shows how long it queued behind other requests' searches (factory_docs.tracing; nothing
without a tracer).
"""

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from factory_docs.config import ROOT, Config
from factory_docs.embedding import Embedder
from factory_docs.index import BM25, NO_FILTER, Hit, SearchFilter, search
from factory_docs.rerank import Reranker
from factory_docs.tracing import span

FILTER_FIELDS = "is_latest"  # a payload field every index built since S2-08 has
ENV_NAME = "QDRANT_URL"


class IndexNotReady(Exception):
    """The index is missing or was built by an older `make index`."""


@dataclass
class Retriever:
    config: Config
    client: QdrantClient
    collection: str
    embedder: Embedder | None  # None for BM25 alone
    reranker: Reranker | None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold `lock`; the wait for it is a `search.lock_wait` span (S4-16)."""
        with span("search.lock_wait"):
            self.lock.acquire()
        try:
            yield
        finally:
            self.lock.release()

    def search(self, question: str, search_filter: SearchFilter = NO_FILTER) -> list[Hit]:
        """The best `[answer] k` hits, best first, with the [search] mode and reranking."""
        return search(
            self.client,
            self.collection,
            question,
            self.embedder,
            self.config.answer.k,
            self.config.search,
            self.config.search.mode,
            search_filter,
            self.reranker,
            self.config.reranking.candidates,
        )

    def info(self, search_filter: SearchFilter = NO_FILTER) -> dict:
        """How hits were found, for the answer record."""
        return {
            "collection": self.collection,
            "mode": self.config.search.mode,
            "embedding_model": self.embedder.model_name if self.embedder else None,
            "reranker": self.reranker.model_name if self.reranker else None,
            "rerank_candidates": self.config.reranking.candidates if self.reranker else None,
            "filter": search_filter.describe(),
        }


def search_settings(config: Config, collection: str | None = None) -> dict:
    """Every setting a service search depends on, for the answer cache key (S4-21): a cached
    answer made with other search settings is another answer. Read from config only, like
    `open_retriever` builds the retriever."""
    reranker = config.reranker_models[config.reranking.model] if config.search.rerank else None
    return {
        "collection": collection or config.answer.collection,
        "mode": config.search.mode,
        "k": config.answer.k,
        "prefetch_k": config.search.prefetch_k,
        "rrf_k": config.search.rrf_k,
        "reranker": reranker.name if reranker else None,
        "rerank_candidates": config.reranking.candidates if reranker else None,
    }


def check_collection(client: QdrantClient, collection: str) -> None:
    if BM25 not in (client.get_collection(collection).config.params.sparse_vectors or {}):
        raise IndexNotReady("The index has no BM25 vectors (built before S2-07); run `make index`")
    sample = client.scroll(collection, limit=1, with_payload=True)[0]
    if sample and FILTER_FIELDS not in (sample[0].payload or {}):
        raise IndexNotReady("The index has no filter fields (built before S2-08); run `make index`")


def index_url(config: Config) -> str | None:
    """The Qdrant server the service and the worker search, or None for the local store."""
    return os.environ.get(ENV_NAME) or config.index.url or None


def open_client(config: Config, url: str | None = None) -> QdrantClient:
    """A client of the server at `url`, else of the local store (which must exist)."""
    if url:
        return QdrantClient(url=url)
    store = ROOT / config.index.path
    if not store.exists():
        raise IndexNotReady(f"No index at {config.index.path}; run `make index` first")
    return QdrantClient(path=str(store))


@contextmanager
def open_retriever(
    config: Config, collection: str | None = None, url: str | None = None
) -> Iterator[Retriever]:
    """A retriever over `collection` (default `[answer] collection`); models load once.

    url: a Qdrant server (S4-11); a server that is down or lacks the collection is
    IndexNotReady, like a missing local store, so the service starts and says why."""
    from factory_docs.embedding import FastEmbedder  # slow imports
    from factory_docs.rerank import FastReranker

    collection = collection or config.answer.collection
    client = open_client(config, url)
    try:
        try:
            check_collection(client, collection)
        except (ResponseHandlingException, UnexpectedResponse) as e:
            raise IndexNotReady(
                f"Qdrant at {url} has no usable collection {collection!r} ({type(e).__name__}); "
                "run `make load-index`"
            ) from e
        embedder = None if config.search.mode == "bm25" else FastEmbedder.from_config(config)
        reranker = FastReranker.from_config(config) if config.search.rerank else None
        yield Retriever(config, client, collection, embedder, reranker)
    finally:
        client.close()

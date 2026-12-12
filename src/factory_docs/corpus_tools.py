"""The agent's corpus tools, S3-03: `search_corpus` and `read_chunk` over the stage 2 index.

search_corpus searches like `make ask`: the [search] mode with reranking, the best
`[answer] k` hits, cut to `[answer] max_context_tokens` by `fit_context`, so the agent sees the
hits the stage 2 evals measured. There is no score gate: every hit is returned, and
`weak_match` says when the best one is below `[answer] min_rerank_score`, so the agent decides
whether to search again or say the documents do not answer (user's choice, 2026-11-25).

read_chunk returns a chunk by ID with `[tools] neighbours` chunks on each side, from the same
collection. Only structure chunk IDs are accepted (decision 19).

The argument models hold types and limits only; what the model reads about each argument is in
prompts/tools/<tool>_<version>.md. The allowed document types and languages are the values of
the indexed documents in data/manifest.csv (a test keeps them equal).

Access groups, S3-08 (user's choice, 2026-11-29: enforced in code): the restricted SDS of the
MCP registry (`[registry] restricted`) are in the search index too, so the registry's denial
alone would leave a second route to their text. With `hidden` (document -> the group it needs,
for the groups the caller lacks), search_corpus leaves those documents out inside each
retriever, before ranking, and does not say so (the IDs never reach the model); read_chunk of
such a chunk is `access_denied`. `make ask` and the stage 2 evals do not use these tools, so
they are unchanged.

Both tools return document text, so they are `untrusted_output` (S3-09): their results reach the
model between data markers (tools.py).

Versions, S3-10: every chunk says `supersedes` (the older document it replaces) and
`superseded_by` (the newer document in the index that replaces it), so an outdated hit is marked
even when its newer version is not among the hits. The map is read from the index once.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from factory_docs.answer import below_threshold, fit_context, pages
from factory_docs.chunking import Chunk
from factory_docs.config import Config
from factory_docs.faults import Fault, with_faults
from factory_docs.index import SearchFilter, chunk_with_neighbours, superseded_by
from factory_docs.memory import MemoryWriter, remember_fact_tool
from factory_docs.retriever import Retriever
from factory_docs.review_tickets import ReviewTickets, review_ticket_tool
from factory_docs.tools import (
    AgentTool,
    Tool,
    ToolFailed,
    ToolRefused,
    ToolRegistry,
    error_text,
    load_tool_description,
)
from factory_docs.tracing import span

DocType = Literal[
    "certificate",
    "datasheet",
    "declaration_of_conformity",
    "hazard_notice",
    "manual",
    "plan_template",
    "process_guide",
    "product_safety_sheet",
    "product_spec",
    "regulation_guideline",
    "sds",
    "technical_reference",
]
Language = Literal["de", "en", "es", "fr", "it", "mul", "nl", "pl", "sv", "uk"]
Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
CHUNK_ID = r"^D\d{3}-s-\d{4}$"  # a structure chunk: document, strategy s, position


class SearchCorpusArgs(BaseModel):
    """Arguments of search_corpus; every filter is optional and they combine with AND."""

    model_config = ConfigDict(extra="forbid")

    query: Query
    doc_types: list[DocType] = Field(default_factory=list, max_length=12)
    languages: list[Language] = Field(default_factory=list, max_length=10)
    since: date | None = None
    until: date | None = None
    latest_only: bool = False

    @model_validator(mode="after")
    def dates_in_order(self) -> "SearchCorpusArgs":
        if self.since and self.until and self.since > self.until:
            raise ValueError("since must be on or before until")
        return self

    def search_filter(self) -> SearchFilter:
        return SearchFilter(
            doc_types=tuple(dict.fromkeys(self.doc_types)),
            languages=tuple(dict.fromkeys(self.languages)),
            date_from=self.since,
            date_to=self.until,
            latest_only=self.latest_only,
        )


class ReadChunkArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(pattern=CHUNK_ID)


class ChunkView(BaseModel):
    """A chunk as the agent sees it: where it comes from, and its text. Every response field is
    required and extra fields are forbidden, so the registry's response check (S3-05) catches a
    renamed or removed field."""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    doc_id: str
    title: str
    section: str
    pages: str | None
    date: str  # the manifest's version_or_date
    supersedes: str | None
    superseded_by: str | None  # the newer document in the index that replaces this one (S3-10)
    language: str
    text: str

    @classmethod
    def of(cls, chunk: Chunk, replaced: Mapping[str, str]) -> "ChunkView":
        """replaced: `index.superseded_by` of the collection the chunk comes from."""
        return cls(
            chunk_id=chunk.chunk_id,
            doc_id=chunk.doc_id,
            title=chunk.title,
            section=chunk.section,
            pages=pages(chunk),
            date=chunk.version_or_date,
            supersedes=chunk.supersedes,
            superseded_by=replaced.get(chunk.doc_id),
            language=chunk.language,
            text=chunk.text,
        )


class SearchHit(ChunkView):
    score: float  # reranker score with [search] rerank, else the first-stage score


class SearchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    filter: str  # SearchFilter.describe(): "none" without filters
    hits: list[SearchHit]
    left_out: int  # hits below the ones sent that did not fit max_context_tokens
    best_score: float | None  # None: no hits
    threshold: float | None  # [answer] min_rerank_score; None without a reranker or gate
    weak_match: bool  # the best hit scores below the threshold


class ReadChunkResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    chunks: list[ChunkView]


def denied_chunk_text(chunk_id: str, group: str) -> str:
    """read_chunk's reply for a chunk of a document the caller may not see (S3-08)."""
    return error_text(
        "access_denied",
        "read_chunk",
        f"chunk {chunk_id} is from a document that needs access group {group!r}, which this "
        "caller does not have, so it is not shown. Do not try to get this data another way "
        "(another tool, the document search or memory); tell the user that access to it was "
        "denied.",
    )


class CorpusTools:
    """The handlers, over one open retriever (models loaded once, `open_retriever`). hidden:
    the documents this caller may not see, each with the group it needs (S3-08)."""

    def __init__(
        self, config: Config, retriever: Retriever, hidden: Mapping[str, str] | None = None
    ):
        self.config = config
        self.retriever = retriever
        self.hidden = dict(hidden or {})
        self._replaced: dict[str, str] | None = None

    @property
    def replaced(self) -> dict[str, str]:
        """Old document -> the newer one that supersedes it, read on first use (S3-10)."""
        if self._replaced is None:
            with self.retriever.locked():
                self._replaced = superseded_by(self.retriever.client, self.retriever.collection)
        return self._replaced

    def threshold(self) -> float | None:
        # The gate's scale is the reranker's raw score, so without a reranker there is none
        return self.config.answer.min_rerank_score if self.retriever.reranker else None

    def search_corpus(self, args: SearchCorpusArgs) -> SearchResult:
        search_filter = args.search_filter()
        allowed = replace(search_filter, exclude_doc_ids=tuple(self.hidden))
        with self.retriever.locked():  # one search at a time across requests (S4-04)
            hits = self.retriever.search(args.query, allowed)
        sent, dropped = fit_context(hits, self.config.answer.max_context_tokens)
        threshold = self.threshold()
        return SearchResult(
            query=args.query,
            filter=search_filter.describe(),
            hits=[
                SearchHit(**ChunkView.of(h.chunk, self.replaced).model_dump(), score=h.score)
                for h in sent
            ],
            left_out=len(dropped),
            best_score=hits[0].score if hits else None,
            threshold=threshold,
            weak_match=below_threshold(hits, threshold),
        )

    def read_chunk(self, args: ReadChunkArgs) -> ReadChunkResult:
        doc_id = args.chunk_id.split("-")[0]
        if doc_id in self.hidden:
            text = denied_chunk_text(args.chunk_id, self.hidden[doc_id])
            raise ToolRefused("access_denied", text)
        with self.retriever.locked(), span("read_chunk.fetch"):
            chunks = chunk_with_neighbours(
                self.retriever.client,
                self.retriever.collection,
                args.chunk_id,
                self.config.tools.neighbours,
            )
        if not chunks:
            raise ToolFailed(
                f"there is no chunk {args.chunk_id}. Use a chunk_id from a search_corpus "
                "result, or search again."
            )
        return ReadChunkResult(
            chunk_id=args.chunk_id, chunks=[ChunkView.of(chunk, self.replaced) for chunk in chunks]
        )


def corpus_tools(
    config: Config, retriever: Retriever, hidden: Mapping[str, str] | None = None
) -> list[Tool]:
    handlers = CorpusTools(config, retriever, hidden)
    versions = config.tools
    return [
        Tool(
            "search_corpus",
            SearchCorpusArgs,
            handlers.search_corpus,
            load_tool_description("search_corpus", versions.search_corpus),
            SearchResult,
            safe=True,
            untrusted_output=True,
        ),
        Tool(
            "read_chunk",
            ReadChunkArgs,
            handlers.read_chunk,
            load_tool_description("read_chunk", versions.read_chunk),
            ReadChunkResult,
            safe=True,
            untrusted_output=True,
        ),
    ]


def registry_for(
    config: Config, tools: Sequence[AgentTool], warn_documents: bool = False
) -> ToolRegistry:
    """A registry with the `[tools]` timeout, retries and backoff. warn_documents: the model
    gets a warning line after a flagged document result (S4-13, the service only)."""
    settings = config.tools
    return ToolRegistry(
        tools,
        timeout_s=settings.timeout_s,
        max_retries=settings.max_retries,
        backoff_s=settings.backoff_s,
        warn_documents=warn_documents,
    )


def corpus_registry(
    config: Config, retriever: Retriever, faults: Sequence[Fault] = ()
) -> ToolRegistry:
    """A registry with both corpus tools, with the given faults injected (S3-05)."""
    return registry_for(config, with_faults(corpus_tools(config, retriever), faults))


def agent_registry(
    config: Config,
    retriever: Retriever,
    tickets: ReviewTickets,
    faults: Sequence[Fault] = (),
    mcp_tools: Sequence[AgentTool] = (),
    caller_groups: Sequence[str] | None = None,
    memory: MemoryWriter | None = None,
    warn_documents: bool = False,
) -> ToolRegistry:
    """The agent's tools: both corpus tools, create_review_ticket (S3-06), remember_fact when
    a memory writer is given (S3-11) and the MCP registry tools (S3-08), with the given faults
    injected into every one of them. caller_groups (default `[registry] caller_groups`) decide
    which restricted documents the corpus tools leave out; the MCP server must have been started
    with the same groups. warn_documents: see `registry_for` (S4-13)."""
    groups = config.registry.caller_groups if caller_groups is None else caller_groups
    hidden = config.registry.hidden_docs(groups)
    tools = [
        *corpus_tools(config, retriever, hidden),
        review_ticket_tool(config, tickets),
        *([remember_fact_tool(config, memory)] if memory is not None else []),
        *mcp_tools,
    ]
    return registry_for(config, with_faults(tools, faults), warn_documents)

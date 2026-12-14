"""Run configuration (config.toml) and secrets (.env), S1-07.

config.toml holds everything that changes a run: prompt version, model slugs, sampling,
timeouts and retries. Keys are never in it; they come from the environment or from .env.
"""

import os
import tomllib
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from factory_docs.chunking import MAX_CHARS

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config.toml"
ENV = ROOT / ".env"


class Settings(BaseModel):
    """Base: an unknown key in config.toml is an error, not silently ignored."""

    model_config = ConfigDict(extra="forbid")


class ExtractionSettings(Settings):
    prompt: str
    prompt_version: str
    max_input_tokens: int = Field(gt=0)
    repair_prompt: str  # one repair attempt for an invalid reply, S1-15
    repair_prompt_version: str


class BudgetSettings(Settings):
    stop_at_usd: float = Field(gt=0)


class ComparisonSettings(Settings):
    """What plain `make run-extraction` runs, S1-17; sampling applies to models that take it."""

    models: list[str] = Field(min_length=1)
    prompt_versions: list[str] = Field(min_length=1)
    sampling: list[str] = Field(min_length=1)


class OpenRouterSettings(Settings):
    base_url: str
    timeout_s: float = Field(gt=0)
    max_retries: int = Field(ge=0)
    backoff_s: float = Field(ge=0)
    # A 429 or 503 whose Retry-After asks for longer than this is not retried (S4-03)
    retry_after_max_s: float = Field(default=20.0, gt=0)


class OllamaSettings(Settings):
    base_url: str
    timeout_s: float = Field(gt=0)
    max_retries: int = Field(ge=0)
    backoff_s: float = Field(ge=0)


class OpenRouterModel(Settings):
    client: Literal["openrouter"]
    slug: str
    reasoning_effort: str | None = None
    max_tokens: int = Field(gt=0)
    # Most cloud models take no sampling (docs/ISSUES.md I-003). For one that does (S1-22),
    # `sampling` names the [sampling] table used when --sampling is not given and
    # `sampling_params` the values of it that are sent: Claude 4+ models reject temperature
    # and top_p in one request.
    sampling: str | None = None
    sampling_params: list[Literal["temperature", "top_p"]] = Field(default_factory=list)
    # USD per 1M tokens and the date they were checked; for metrics only, never sent (S1-11)
    price_in_usd_per_mtok: float = Field(ge=0)
    price_out_usd_per_mtok: float = Field(ge=0)
    price_checked: date

    @model_validator(mode="after")
    def sampling_with_params(self) -> "OpenRouterModel":
        if (self.sampling is None) != (not self.sampling_params):
            raise ValueError("set sampling and sampling_params together, or neither")
        return self


PRICE_FIELDS = {"price_in_usd_per_mtok", "price_out_usd_per_mtok", "price_checked"}


class OllamaModel(Settings):
    client: Literal["ollama"]
    slug: str  # Ollama tag, e.g. gemma4:e4b
    num_ctx: int = Field(gt=0)  # context window; required, the server default is too small
    num_predict: int = Field(gt=0)  # max output tokens
    think: bool = False
    sampling: str  # [sampling] table used when no --sampling is given, S1-10


class SamplingConfig(Settings):
    temperature: float = Field(ge=0, le=2)
    top_p: float = Field(gt=0, le=1)


# The `client` field picks the model type, like an enum with associated values.
ModelConfig = Annotated[OpenRouterModel | OllamaModel, Field(discriminator="client")]


def accepts_sampling(model: OpenRouterModel | OllamaModel) -> bool:
    """Ollama models always; a cloud model only if config.toml names its sampling (I-003)."""
    return isinstance(model, OllamaModel) or model.sampling is not None


def sent_sampling(model: OpenRouterModel | OllamaModel, values: SamplingConfig) -> dict:
    """The sampling values sent to the model: all of them to Ollama, `sampling_params` to a
    cloud model."""
    sent = values.model_dump()
    if isinstance(model, OpenRouterModel):
        sent = {name: value for name, value in sent.items() if name in model.sampling_params}
    return sent


class EmbeddingModel(Settings):
    """A FastEmbed model, S2-06. FastEmbed adds no prefixes itself, so the ones the model card
    asks for are set here and added to every query or passage."""

    name: str  # the FastEmbed model name, e.g. intfloat/multilingual-e5-large
    query_prefix: str = ""
    passage_prefix: str = ""


class EmbeddingSettings(Settings):
    model: str  # key in [embedding_models]: the model the index uses, picked in S2-06
    compare: list[str] = Field(min_length=1)  # what `make compare-embeddings` measures
    batch_size: int = Field(gt=0)
    cache_dir: str  # model downloads, relative to the repo root (gitignored)


class RerankerModel(Settings):
    """A FastEmbed cross-encoder, S2-08."""

    name: str  # the FastEmbed model name, e.g. BAAI/bge-reranker-v2-m3


class RerankingSettings(Settings):
    model: str  # key in [reranker_models]: the model search uses, picked in S2-08
    compare: list[str] = Field(min_length=1)  # what `make compare-rerankers` measures
    candidates: int = Field(gt=0)  # first-stage hits the reranker rescores
    batch_size: int = Field(gt=0)


class IndexSettings(Settings):
    path: str  # Qdrant local storage, relative to the repo root (gitignored)
    collections: dict[str, str] = Field(min_length=1)  # collection name: chunks file
    # S4-11 (decision 34): a Qdrant server the service and the worker search instead of `path`
    # (QDRANT_URL in the environment wins; compose sets it). Empty: local mode. The CLI and the
    # evals always search the local store.
    url: str = Field(default="", pattern=r"^(https?://\S+)?$")


SearchMode = Literal["vector", "bm25", "hybrid"]


class SearchSettings(Settings):
    """Retrieval, S2-07. bm25_k1 and bm25_b are baked into the index by `make index`."""

    mode: SearchMode  # what `make search` runs when no MODE is given
    rerank: bool  # whether `make search` reranks when RERANK is not given, S2-08
    prefetch_k: int = Field(gt=0)  # candidates each retriever hands to fusion
    rrf_k: int = Field(gt=0)  # RRF constant: score = sum of 1 / (rrf_k + rank)
    bm25_k1: float = Field(gt=0)  # term-frequency saturation
    bm25_b: float = Field(ge=0, le=1)  # length normalization: 0 none, 1 full


RERANK_SUFFIX = "+rerank"


class RetrievalEvalSettings(Settings):
    """What `make eval-retrieval` measures, S2-10. A setup is a search mode, optionally with
    `+rerank` (the [reranking] model rescores [reranking] candidates first-stage hits)."""

    ks: list[int] = Field(min_length=1)  # recall@k for each k; the largest k is the search depth
    setups: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def valid(self) -> "RetrievalEvalSettings":
        if any(k <= 0 for k in self.ks) or self.ks != sorted(set(self.ks)):
            raise ValueError("[retrieval_eval] ks must be positive, distinct and ascending")
        if len(set(self.setups)) != len(self.setups):
            raise ValueError("[retrieval_eval] setups must be distinct")
        for name in self.setups:
            if name.removesuffix(RERANK_SUFFIX) not in ("vector", "bm25", "hybrid"):
                raise ValueError(
                    f"[retrieval_eval] unknown setup {name!r}: vector, bm25 or hybrid, "
                    "with +rerank optional"
                )
        return self

    @property
    def depth(self) -> int:
        return self.ks[-1]


# The rendered context must hold the largest chunk: MAX_CHARS of text plus its `<chunk ...>` tag
# line (467 characters at most in the corpus, 2026-11-21), at 4 characters per token.
CHUNK_TAG_CHARS = 500
MIN_CONTEXT_TOKENS = (MAX_CHARS + CHUNK_TAG_CHARS) // 4


class AnswerSettings(Settings):
    """The answer pipeline, S2-13: retrieve, fit a token budget, answer, check citations."""

    model: str  # key in [models], decision 15
    prompt: str
    prompt_version: str
    repair_prompt: str  # one repair attempt for an answer that fails validation
    repair_prompt_version: str
    collection: str  # key in [index] collections, decision 19
    k: int = Field(gt=0)  # search hits offered to the budget, best first
    max_context_tokens: int = Field(ge=MIN_CONTEXT_TOKENS)  # estimate of the rendered chunks
    stop_at_usd: float = Field(gt=0)  # stage 2 budget guard over results/answers/, decision 18
    # S2-14: refuse without a model call when the best hit's reranker score is below this; the
    # scale is the cross-encoder's raw score, so it needs [search] rerank. None: no gate.
    min_rerank_score: float | None = None


class RefusalEvalSettings(Settings):
    """What `make eval-refusal` measures, S2-14: these versions of the [answer] prompt, each on
    every development question, with the score gate off so the model's own status is seen."""

    prompt_versions: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct(self) -> "RefusalEvalSettings":
        if len(set(self.prompt_versions)) != len(self.prompt_versions):
            raise ValueError("[refusal_eval] prompt_versions must be distinct")
        return self


class JudgeSettings(Settings):
    """The LLM judges of `make eval`, S2-18: answer quality against the test set's reference
    answer, and whether each claim is supported by the chunks that were sent. One versioned
    prompt each; the model is a key in [models]."""

    model: str
    quality_prompt: str
    quality_prompt_version: str
    faithfulness_prompt: str
    faithfulness_prompt_version: str


class RunServiceSettings(Settings):
    """The stage 4 one-command run, `make run` (S4-22; evals/service_run.py). key: the `[api.keys]`
    name it sends as (its secret: `API_KEYS` in .env). The samples are IDs of existing labelled
    items: ask, stream and job of the stage 2 test set, attack of evals/guardrail_cases.toml,
    ticket of evals/agent_tasks.toml. bench_runs and bench_concurrency: the short benchmark.
    wait_s: how long it waits for the stack to be ready (the first start builds the index).
    job_wait_s: how long it waits for the sample job. min_daily_room_usd: what the key's day must
    still have before the run starts."""

    key: str
    ask: str
    stream: str
    attack: str
    job: list[str] = Field(min_length=1)
    ticket: str
    bench_runs: int = Field(ge=0)
    bench_concurrency: int = Field(ge=0)
    wait_s: float = Field(gt=0)
    job_wait_s: float = Field(gt=0)
    min_daily_room_usd: float = Field(ge=0)


class RunSettings(Settings):
    """The one-command runs: the development questions `make run-rag` answers as samples (S2-15),
    the tasks `make run-agent` runs as sample dialogs (S3-15), and the stage 4 run (S4-22)."""

    sample_questions: list[str] = Field(min_length=1)  # IDs in evals/dev_questions.toml
    agent_samples: list[str] = Field(min_length=1)  # IDs in evals/agent_tasks.toml
    service: RunServiceSettings

    @model_validator(mode="after")
    def distinct(self) -> "RunSettings":
        for name in ("sample_questions", "agent_samples"):
            ids = getattr(self, name)
            if len(set(ids)) != len(ids):
                raise ValueError(f"[run] {name} must be distinct")
        return self


class EvalGateSettings(Settings):
    """`make eval-gate`, S2-20: the thresholds that fail `make run-rag` and CI. Rates in [0, 1]
    over the retrieval results and the latest test-set run; rules in docs/METRICS.md."""

    retrieval_collection: str  # key in [index] collections
    retrieval_setup: str  # one of [retrieval_eval] setups
    min_mrr: float = Field(ge=0, le=1)
    min_recall_at_5: float = Field(ge=0, le=1)  # needs 5 in [retrieval_eval] ks
    min_passed: float = Field(ge=0, le=1)
    min_unanswerable_refused: float = Field(ge=0, le=1)
    min_judge_correct: float = Field(ge=0, le=1)
    min_claims_supported: float = Field(ge=0, le=1)
    max_not_judged: int = Field(ge=0)


class AgentGateSettings(Settings):
    """`make agent-gate`, S4-02 (decision 41): the thresholds the stage 3 task set must keep
    through stage 4. Rates in [0, 1] over the newest full `make eval-agent` run; rules in
    docs/METRICS.md."""

    min_pass_rate: float = Field(ge=0, le=1)
    min_required_tools: float = Field(ge=0, le=1)
    max_unauthorised_actions: int = Field(ge=0)


class ToolSettings(Settings):
    """The agent's corpus tools, S3-03: which description file each tool is described with
    (prompts/tools/<tool>_<version>.md), how long one call may take, and how many chunks on
    each side read_chunk adds; S3-05: how often a safe tool is retried, and the first wait;
    S3-06: the review ticket tool's description and its outbox (a path from the repo root);
    S3-11: the remember_fact tool's description."""

    search_corpus: str
    read_chunk: str
    create_review_ticket: str
    outbox: str
    remember_fact: str
    timeout_s: float = Field(gt=0)
    neighbours: int = Field(ge=0, le=3)
    max_retries: int = Field(ge=0, le=5)  # S3-05: retries of a safe tool on 429 / 503 / timeout
    backoff_s: float = Field(ge=0)  # the first wait; it doubles on each retry


class AgentSettings(Settings):
    """The agent loop, S3-04: the model, the system prompt, and the limits of one request
    (model calls, tokens, $, seconds); stop_at_usd is the stage 3 guard over results/agent/
    (decision 29). S3-08: mcp_tools is the client-side allowlist of the registry server's tools
    the agent may use; a listed tool not in it is ignored, and one missing from the list stops
    the start."""

    model: str  # key in [models]; must be an OpenRouter model (tool calling)
    prompt: str
    prompt_version: str
    max_steps: int = Field(ge=2)  # at least one tool step and the wrap-up call
    max_tokens: int = Field(gt=0)
    max_usd: float = Field(gt=0)
    request_timeout_s: float = Field(gt=0)
    stop_at_usd: float = Field(gt=0)
    mcp_tools: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]] = Field(min_length=1)


class MemorySettings(Settings):
    """The agent's memory, S3-11 (decision 25). dir (from the repo root, gitignored) holds the
    long-term store and the session files. fact_keys are the only keys remember_fact may write,
    and each fact expires fact_ttl_days after it was stored. A session's earlier turns are sent
    while they are estimated at history_max_tokens or less; older turns are folded into a
    summary of at most summary_max_words words by the summary prompt, on the agent model.
    Feedback (S3-12): a correction expires correction_ttl_days after it was stored, the newest
    max_corrections_shown are shown to the model, and its text has at most correction_max_chars."""

    dir: str
    fact_keys: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]] = Field(min_length=1)
    fact_ttl_days: int = Field(gt=0)
    history_max_tokens: int = Field(gt=0)
    summary_max_words: int = Field(gt=0)
    summary_prompt: str
    summary_prompt_version: str
    max_corrections_shown: int = Field(gt=0)
    correction_ttl_days: int = Field(gt=0)
    correction_max_chars: int = Field(gt=0)

    @model_validator(mode="after")
    def distinct(self) -> "MemorySettings":
        if len(set(self.fact_keys)) != len(self.fact_keys):
            raise ValueError("[memory] fact_keys must be distinct")
        return self


GROUP = r"^[a-z][a-z0-9_]{0,31}$"
DOC_ID = r"^D\d{3}$"


class RegistrySettings(Settings):
    """The MCP SDS registry, S3-07 (decision 23): where its SQLite file is built, which stage 1
    cell it is built from (model key and prompt version), the access groups (every record in
    default_group unless listed under restricted), the groups a caller has unless the server is
    started with others, how many records one call returns, and the tool description versions."""

    database: str  # a path from the repo root
    model: str  # key in [models]
    prompt_version: str
    default_group: Annotated[str, Field(pattern=GROUP)]
    restricted: dict[
        Annotated[str, Field(pattern=GROUP)], list[Annotated[str, Field(pattern=DOC_ID)]]
    ]
    caller_groups: list[Annotated[str, Field(pattern=GROUP)]] = Field(min_length=1)
    max_results: int = Field(ge=1, le=20)
    lookup_product: str
    find_by_cas: str

    @model_validator(mode="after")
    def groups_are_distinct(self) -> "RegistrySettings":
        if self.default_group in self.restricted:
            raise ValueError(f"[registry] {self.default_group!r} is both default and restricted")
        seen: dict[str, str] = {}
        for group, doc_ids in self.restricted.items():
            for doc_id in doc_ids:
                if doc_id in seen:
                    raise ValueError(f"[registry] {doc_id} is in {seen[doc_id]!r} and {group!r}")
                seen[doc_id] = group
        return self

    def groups(self) -> set[str]:
        return {self.default_group, *self.restricted}

    def hidden_docs(self, caller_groups: Sequence[str]) -> dict[str, str]:
        """The restricted documents a caller with these groups may not see, each with the group
        it needs, sorted by ID (S3-08: the agent's corpus tools leave them out too)."""
        return dict(
            sorted(
                (doc_id, group)
                for group, doc_ids in self.restricted.items()
                if group not in caller_groups
                for doc_id in doc_ids
            )
        )


KEY_NAME = r"^[a-z][a-z0-9_-]{0,31}$"


class ApiKeySettings(Settings):
    """One API key's access (S4-05, decision 38). The secret lives in .env (`API_KEYS`), never
    here. groups: the caller's access groups (they replace `[registry] caller_groups`).
    S4-09 (service.quota): requests_per_minute is a fixed 60 s window over /v1/ask and the
    stream (a job of N questions counts N), and daily_usd is the key's spend per UTC day."""

    groups: list[Annotated[str, Field(pattern=GROUP)]] = Field(min_length=1)
    requests_per_minute: int = Field(gt=0)
    daily_usd: float = Field(gt=0)


class ApiSettings(Settings):
    """The service (S4-05; factory_docs.service). Paths are from the repo root (gitignored).
    stop_at_usd is the stage 4 guard (decision 42): a total in Redis, seeded from the logs in
    results_dir when Redis has none (S4-09, service.quota); retry_after_s is the
    `Retry-After` of a 503. S4-07: Redis (sessions, memory, pending actions), the session lock,
    the pending-action lifetime and the ticket description the service uses. S4-08: the
    answer cache's lifetime (0: no cache)."""

    max_question_chars: int = Field(gt=0)
    retry_after_s: int = Field(gt=0)
    stop_at_usd: float = Field(gt=0)
    results_dir: str
    traces_dir: str
    outbox: str
    feedback_log: str
    redis_url: str = Field(pattern=r"^rediss?://")
    session_ttl_days: int = Field(gt=0)
    session_lock_ttl_s: int = Field(gt=0)
    session_wait_s: float = Field(ge=0)
    action_ttl_hours: int = Field(gt=0)
    create_review_ticket: str
    cache_ttl_s: int = Field(ge=0)
    keys: dict[Annotated[str, Field(pattern=KEY_NAME)], ApiKeySettings] = Field(min_length=1)


class JobSettings(Settings):
    """Background jobs (S4-10, decision 35; factory_docs.service.jobs and factory_docs.worker).
    max_questions: questions in one job (each takes a rate slot when the job is submitted).
    max_attempts: how many workers may start a job; a job whose worker stopped beating that
    often is failed. heartbeat_s: how often a worker refreshes its heartbeat, which expires
    after heartbeat_ttl_s. poll_s: how long a worker waits on the queue before it looks for dead
    workers again. ttl_hours: how long a finished job's record stays in Redis."""

    max_questions: int = Field(gt=0)
    max_attempts: int = Field(gt=0)
    heartbeat_s: float = Field(gt=0)
    heartbeat_ttl_s: int = Field(gt=0)
    poll_s: int = Field(gt=0)
    ttl_hours: int = Field(gt=0)

    @model_validator(mode="after")
    def heartbeat_outlives_its_interval(self) -> "JobSettings":
        if self.heartbeat_ttl_s <= 2 * self.heartbeat_s:
            raise ValueError(
                "[jobs] heartbeat_ttl_s must be above 2 x heartbeat_s, or one late beat makes a "
                "live worker look dead"
            )
        return self


class FallbackSettings(Settings):
    """The model fallback (S4-15, decision 40; factory_docs.fallback). model: a key in [models],
    an OpenRouter model that is not [agent] model; empty turns the fallback off. cooldown_s: how
    long a process skips the primary after it failed (the circuit breaker). stale_ttl_s: how long
    a cached primary answer is kept under the looser stale key, for a degraded answer when both
    models fail."""

    model: str = ""
    cooldown_s: float = Field(ge=0)
    stale_ttl_s: int = Field(ge=0)


class MetricsSettings(Settings):
    """Prometheus metrics (S4-17, decision 36; service.metrics). The API serves them at
    `GET /metrics`; the worker, a separate process, on its own worker_host:worker_port (0: none,
    as in the tests; `METRICS_HOST` in the environment wins over worker_host, and compose sets
    it to 0.0.0.0 so Prometheus can reach the container). redis_timeout_s: how long a scrape
    waits for the shared numbers in Redis (the queue, the budgets, the rate windows) before it
    reports `fd_redis_up 0`."""

    worker_host: str
    worker_port: int = Field(ge=0, le=65535)
    redis_timeout_s: float = Field(gt=0)


class BenchSettings(Settings):
    """The benchmark of the running service (S4-20; evals/bench.py, `make bench`). queries: the
    file of question IDs, from the repo root. key: the `[api.keys]` name it sends as (its secret
    comes from `API_KEY` in the environment, else from `API_KEYS` in .env). runs: sequential runs
    of every question after the cold request. concurrency: clients sending at once in the last
    phase. request_timeout_s: the client's wait for one answer. trace_wait_s: the wait for a
    finished request's spans to reach its saved trace."""

    queries: str
    key: str = Field(pattern=KEY_NAME)
    runs: int = Field(gt=0)
    concurrency: int = Field(gt=0)
    request_timeout_s: float = Field(gt=0)
    trace_wait_s: float = Field(gt=0)


class BenefitSettings(Settings):
    """The benefit comparison (S5-02; factory_docs.benefit, `make benefit-*`). questions and
    manual: the benefit set and the person's timing file, from the repo root. max_seconds: the
    time cap of one manual answer. runs: how often `make benefit-run` sends every question.
    labour_cost_eur_per_hour: the cost of an hour of a person's work, cited with its source, URL
    and the date it was checked; usd_per_eur converts it, with the ECB reference date it is
    from."""

    questions: str
    manual: str
    max_seconds: int = Field(gt=0)
    runs: int = Field(gt=0)
    labour_cost_eur_per_hour: float = Field(gt=0)
    labour_cost_source: str = Field(min_length=1)
    labour_cost_url: str = Field(pattern=r"^https://")
    labour_cost_checked: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    usd_per_eur: float = Field(gt=0)
    usd_per_eur_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    usd_per_eur_url: str = Field(pattern=r"^https://")
    usd_per_eur_checked: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class WalkthroughSettings(Settings):
    """One request through every layer (S5-05; evals/walkthrough.py, `make walkthrough`). key: the
    `[api.keys]` name it sends as. question and fallback_question: IDs of the benefit set;
    pii_suffix is added to question so the PII mask shows. job: test-set IDs of one background
    job. fallback_port and fallback_faults: the throwaway second API container with
    MODEL_FAULTS. ready_wait_s, job_wait_s and trace_wait_s: how long it waits for that
    container, the job and a saved trace. out_dir: the record, from the repo root."""

    key: str
    question: str
    pii_suffix: str = Field(min_length=1)
    job: list[str] = Field(min_length=1)
    fallback_question: str
    fallback_port: int = Field(gt=1024, lt=65536)
    fallback_faults: str = Field(min_length=1)
    ready_wait_s: float = Field(gt=0)
    job_wait_s: float = Field(gt=0)
    trace_wait_s: float = Field(gt=0)
    out_dir: str

    @model_validator(mode="after")
    def distinct_questions(self) -> "WalkthroughSettings":
        if self.question == self.fallback_question:
            raise ValueError(
                "[walkthrough] fallback_question must differ from question, which is cached by "
                "then, so the fallback would never be called"
            )
        return self


class Config(Settings):
    extraction: ExtractionSettings
    budget: BudgetSettings
    comparison: ComparisonSettings
    openrouter: OpenRouterSettings
    ollama: OllamaSettings
    models: dict[str, ModelConfig]
    sampling: dict[str, SamplingConfig]
    embedding: EmbeddingSettings
    embedding_models: dict[str, EmbeddingModel]
    index: IndexSettings
    search: SearchSettings
    reranking: RerankingSettings
    reranker_models: dict[str, RerankerModel]
    retrieval_eval: RetrievalEvalSettings
    answer: AnswerSettings
    refusal_eval: RefusalEvalSettings
    judge: JudgeSettings
    run: RunSettings
    eval_gate: EvalGateSettings
    agent_gate: AgentGateSettings
    tools: ToolSettings
    agent: AgentSettings
    registry: RegistrySettings
    memory: MemorySettings
    api: ApiSettings
    jobs: JobSettings
    fallback: FallbackSettings
    metrics: MetricsSettings
    bench: BenchSettings
    benefit: BenefitSettings
    walkthrough: WalkthroughSettings

    @model_validator(mode="after")
    def api_key_groups_exist(self) -> "Config":
        for name, key in self.api.keys.items():
            unknown = set(key.groups) - self.registry.groups()
            if unknown:
                raise ValueError(f"[api.keys.{name}] groups: unknown groups {sorted(unknown)}")
        if self.api.session_lock_ttl_s <= self.agent.request_timeout_s:
            raise ValueError(
                "[api] session_lock_ttl_s must be above [agent] request_timeout_s, or a lock "
                "can expire while its request still runs"
            )
        run = self.run.service
        if run.key not in self.api.keys:
            raise ValueError(f"[run.service] key {run.key!r} has no [api.keys.{run.key}] table")
        if len(run.job) > self.jobs.max_questions:
            raise ValueError("[run.service] job has more questions than [jobs] max_questions")
        walk = self.walkthrough
        if walk.key not in self.api.keys:
            raise ValueError(f"[walkthrough] key {walk.key!r} has no [api.keys.{walk.key}] table")
        if len(walk.job) > self.jobs.max_questions:
            raise ValueError("[walkthrough] job has more questions than [jobs] max_questions")
        for name, key in self.api.keys.items():
            if self.jobs.max_questions > key.requests_per_minute:
                raise ValueError(
                    f"[jobs] max_questions is above [api.keys.{name}] requests_per_minute, so "
                    "a full job could never be admitted"
                )
        return self

    @model_validator(mode="after")
    def bench_fits_its_key(self) -> "Config":
        key = self.api.keys.get(self.bench.key)
        if key is None:
            name = self.bench.key
            raise ValueError(f"[bench] key {name!r}: no [api.keys.{name}] table")
        if key.requests_per_minute < self.bench.concurrency:
            raise ValueError(
                f"[bench] concurrency is above [api.keys.{self.bench.key}] requests_per_minute, "
                "so the concurrent clients would be rate-limited"
            )
        if self.bench.request_timeout_s <= self.agent.request_timeout_s:
            raise ValueError(
                "[bench] request_timeout_s must be above [agent] request_timeout_s, so the "
                "agent's own limit ends a slow request before the client gives up"
            )
        return self

    @model_validator(mode="after")
    def agent_model_calls_tools(self) -> "Config":
        model = self.models.get(self.agent.model)
        if model is None:
            raise ValueError(
                f"[agent] model {self.agent.model!r}: no [models.{self.agent.model!r}] table"
            )
        if not isinstance(model, OpenRouterModel):
            raise ValueError(
                f"[agent] model {self.agent.model!r}: tool calling needs an OpenRouter model"
            )
        return self

    @model_validator(mode="after")
    def fallback_model_calls_tools(self) -> "Config":
        key = self.fallback.model
        if not key:
            return self
        model = self.models.get(key)
        if model is None:
            raise ValueError(f"[fallback] model {key!r}: no [models.{key!r}] table")
        if not isinstance(model, OpenRouterModel):
            raise ValueError(f"[fallback] model {key!r}: tool calling needs an OpenRouter model")
        if key == self.agent.model:
            raise ValueError(f"[fallback] model {key!r} is [agent] model: it cannot replace itself")
        return self

    @model_validator(mode="after")
    def answer_names_exist(self) -> "Config":
        if self.answer.model not in self.models:
            raise ValueError(
                f"[answer] model {self.answer.model!r}: no [models.{self.answer.model!r}] table"
            )
        if self.answer.collection not in self.index.collections:
            raise ValueError(
                f"[answer] collection {self.answer.collection!r}: not in [index] collections"
            )
        if self.judge.model not in self.models:
            raise ValueError(
                f"[judge] model {self.judge.model!r}: no [models.{self.judge.model!r}] table"
            )
        if self.answer.min_rerank_score is not None and not self.search.rerank:
            raise ValueError(
                "[answer] min_rerank_score is a reranker score: it needs [search] rerank = true"
            )
        return self

    @model_validator(mode="after")
    def eval_gate_names_exist(self) -> "Config":
        gate = self.eval_gate
        if gate.retrieval_collection not in self.index.collections:
            raise ValueError(
                f"[eval_gate] retrieval_collection {gate.retrieval_collection!r}: "
                "not in [index] collections"
            )
        if gate.retrieval_setup not in self.retrieval_eval.setups:
            raise ValueError(
                f"[eval_gate] retrieval_setup {gate.retrieval_setup!r}: "
                "not in [retrieval_eval] setups"
            )
        if 5 not in self.retrieval_eval.ks:
            raise ValueError("[eval_gate] min_recall_at_5 needs 5 in [retrieval_eval] ks")
        return self

    @model_validator(mode="after")
    def embedding_names_exist(self) -> "Config":
        for key in [self.embedding.model, *self.embedding.compare]:
            if key not in self.embedding_models:
                raise ValueError(f"[embedding] model {key!r}: no [embedding_models.{key!r}] table")
        return self

    @model_validator(mode="after")
    def reranker_names_exist(self) -> "Config":
        for key in [self.reranking.model, *self.reranking.compare]:
            if key not in self.reranker_models:
                raise ValueError(f"[reranking] model {key!r}: no [reranker_models.{key!r}] table")
        return self

    @model_validator(mode="after")
    def default_sampling_exists(self) -> "Config":
        for key, model in self.models.items():
            if accepts_sampling(model) and model.sampling not in self.sampling:
                raise ValueError(f"model {key!r}: no [sampling.{model.sampling!r}] table")
        return self

    @model_validator(mode="after")
    def registry_model_exists(self) -> "Config":
        key = self.registry.model
        if key not in self.models:
            raise ValueError(f"[registry] model {key!r}: no [models.{key!r}] table")
        unknown = set(self.registry.caller_groups) - self.registry.groups()
        if unknown:
            raise ValueError(f"[registry] caller_groups: unknown groups {sorted(unknown)}")
        return self

    @model_validator(mode="after")
    def comparison_names_exist(self) -> "Config":
        for key in self.comparison.models:
            if key not in self.models:
                raise ValueError(f"[comparison] model {key!r}: no [models.{key!r}] table")
        for name in self.comparison.sampling:
            if name not in self.sampling:
                raise ValueError(f"[comparison] sampling {name!r}: no [sampling.{name!r}] table")
        return self


def load_config(path: Path = CONFIG) -> Config:
    with path.open("rb") as f:
        return Config.model_validate(tomllib.load(f))


def resolve_sampling(
    config: Config, model_key: str, name: str | None = None
) -> tuple[str, SamplingConfig] | None:
    """The sampling configuration a run uses: `name`, else the model's default.

    None for a model that takes no temperature/top_p (most cloud models, docs/ISSUES.md I-003).
    """
    model = config.models[model_key]
    if not accepts_sampling(model):
        if name is not None:
            raise ValueError(
                f"model {model_key!r} does not accept sampling parameters (docs/ISSUES.md I-003)"
            )
        return None
    name = name or model.sampling
    if name not in config.sampling:
        raise ValueError(f"unknown sampling {name!r}; config.toml has {', '.join(config.sampling)}")
    return name, config.sampling[name]


def run_params(config: Config, model_key: str, sampling: str | None = None) -> dict:
    """The parameters a run sends, as logged in every result record and run.json.

    `sampling` is None for a model that takes none: no temperature/top_p is sent, so the
    provider's default applies (docs/ISSUES.md I-003). Otherwise it holds the table name and
    the values really sent (for Haiku 4.5 only temperature, S1-22).
    """
    model = config.models[model_key]
    params = model.model_dump(
        exclude={"client", "slug", "sampling", "sampling_params", *PRICE_FIELDS}
    )
    resolved = resolve_sampling(config, model_key, sampling)
    params["sampling"] = None
    if resolved:
        name, values = resolved
        params["sampling"] = {"name": name, **sent_sampling(model, values)}
    return params


def params_match(saved: dict | None, current: dict) -> bool:
    """Whether a saved run's params are `current`; runs before S1-16 had no cloud sampling key."""
    return {"sampling": None, **(saved or {})} == current


def load_env(path: Path = ENV) -> None:
    """Read KEY=VALUE lines from .env into os.environ; variables already set win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def require_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set: copy .env.example to .env and fill it in")
    return value

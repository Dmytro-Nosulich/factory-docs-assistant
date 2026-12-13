"""The answer cache in Redis (S4-08): a repeated question without a session is answered from
Redis, with no model call.

A cached answer must be one a fresh run would give, and serving it must skip nothing the run
would have done. So the key is a sha256 over everything the answer depends on:
- the question, normalized by NFKC, casefold and collapsed whitespace only (user's choice: a
  punctuation difference such as "-17" and "17" is another question). S4-12 masks PII first;
- the model slug, the agent prompt (name, version, file hash) and every tool description the
  service gives the model (version and file hash), plus the MCP server's version and allowlist;
- the index build (the hash of data/index/index_build.json, read when the service starts and
  opens the index) and the registry file (each request starts the MCP server on it);
- the search settings (S4-21): collection, mode, k, the fusion settings, the reranker and how
  many candidates it rescores, so an answer found with other search settings is not served;
- the caller's access groups: an `ehs` key sees records a `public` key does not;
- the hash of the memory block the prompt would show (long-term facts and corrections; user's
  choice). Keys with no memory share entries; a key that stored "answer in German", or rated an
  answer down, gets its own.
The API key's name is not in it, so keys with the same groups and memory share an entry.

Only stateless requests are looked up (a session turn depends on the dialog, so it is bypassed),
and `not_cacheable` keeps out every answer that a fresh run could answer differently or that had
an effect a hit would skip. An entry expires after `[api] cache_ttl_s` (0 turns the cache off).

Stale entries (S4-15, decision 40; user's choice): every stored answer is also kept under a looser
key, `stale_key`, for `[fallback] stale_ttl_s` (7 days). It hashes only the question, the groups
and the memory block, not the model, prompt, tools or index. It is read only when both models
have failed, and the reply then says that the answer is an earlier one and when it was stored
(service.app, a degraded answer). The groups and the memory stay in it, so an `ehs` answer never
reaches a `public` key, and an answer shaped by one key's correction never reaches another key.
An answer the fallback model wrote is not stored, under either key.
"""

import hashlib
import json
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from redis.asyncio import Redis

from factory_docs.agent import AgentRun
from factory_docs.config import ROOT, Config
from factory_docs.fallback import fallback_used
from factory_docs.memory import TOOL as REMEMBER_FACT
from factory_docs.prompts import load_prompt
from factory_docs.registry_server import VERSION as REGISTRY_VERSION
from factory_docs.retriever import search_settings
from factory_docs.review_tickets import TOOL as CREATE_REVIEW_TICKET
from factory_docs.service.output_checks import output_checks
from factory_docs.service.state import PREFIX
from factory_docs.tools import load_tool_description

# An API key name starts with a letter (auth.KEY_NAME), so no key's own `fd:<name>:` keys can
# collide with these.
KEY_PREFIX = f"{PREFIX}:_cache:"
STALE_PREFIX = f"{PREFIX}:_stale:"  # S4-15
INDEX_RECORD = "index_build.json"  # next to the Qdrant folder, written by `make index`
CACHEABLE_CITATIONS = ("ok", "repaired", "none")
# Tool outcomes that depend on the moment, not on the question: the answer would say "the
# service is unavailable". access_denied, needs_input, invalid_arguments are kept: they follow
# from the question and the groups, which the key holds.
TRANSIENT = ("tool_error", "timeout", "unavailable", "bad_response")


def normalize_question(text: str) -> str:
    """The question as the key sees it: NFKC, casefold, whitespace collapsed."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def short_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def index_build_id(config: Config) -> str | None:
    """The hash of the index's build record, or None when there is none (no caching then)."""
    path = (ROOT / config.index.path).parent / INDEX_RECORD
    try:
        return short_hash(path.read_bytes())
    except OSError:
        return None


def file_hash(path: Path) -> str | None:
    try:
        return short_hash(path.read_bytes())
    except OSError:
        return None


def cache_basis(config: Config, index_build: str) -> dict:
    """What an answer depends on apart from the question, the groups and the memory. Read for
    every request (a few small files), so an edited prompt or tool file changes the key as soon
    as the agent uses it."""
    agent = config.agent
    prompt = load_prompt(agent.prompt, agent.prompt_version)
    versions = {
        "search_corpus": config.tools.search_corpus,
        "read_chunk": config.tools.read_chunk,
        REMEMBER_FACT: config.tools.remember_fact,
        CREATE_REVIEW_TICKET: config.tools.create_review_ticket,  # the service's ([api])
        "lookup_product": config.registry.lookup_product,
        "find_by_cas": config.registry.find_by_cas,
    }
    tools = {}
    for name, version in sorted(versions.items()):
        description = load_tool_description(name, version)
        tools[name] = {"version": version, "sha256": description.sha256}
    return {
        "model": config.models[agent.model].slug,
        "prompt": {"name": prompt.name, "version": prompt.version, "sha256": prompt.sha256},
        "tools": tools,
        "mcp": {"server_version": REGISTRY_VERSION, "allowed": list(agent.mcp_tools)},
        "index_build": index_build,
        "search": search_settings(config),
        "registry": file_hash(ROOT / config.registry.database),
    }


def cache_key(basis: dict, question: str, groups: Sequence[str], memory_block: str) -> str:
    return KEY_PREFIX + _digest({"basis": basis}, question, groups, memory_block)


def stale_key(question: str, groups: Sequence[str], memory_block: str) -> str:
    """The looser key of the same answer (S4-15): no basis, so a new prompt, model, tool
    description or index build still finds it."""
    return STALE_PREFIX + _digest({}, question, groups, memory_block)


def _digest(extra: dict, question: str, groups: Sequence[str], memory_block: str) -> str:
    parts = extra | {
        "question": normalize_question(question),
        "groups": sorted(set(groups)),
        "memory": hashlib.sha256(memory_block.encode("utf-8")).hexdigest(),
    }
    canonical = json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def not_cacheable(run: AgentRun, config: Config, pending: Sequence = ()) -> str | None:
    """Why this answer is not stored, or None when it may be. pending: the request's pending
    actions."""
    if run.stop_reason != "answered" or run.partial:
        return f"stop_reason {run.stop_reason}" + (" (partial)" if run.partial else "")
    if run.citations not in CACHEABLE_CITATIONS:
        return f"citations {run.citations}"
    checks = output_checks(run)
    if checks.blocked:
        return "blocked by a guardrail"
    if checks.documents_flagged:  # S4-13: an answer that read a suspicious document is not kept
        return f"suspicious_instruction in {', '.join(checks.documents_flagged)}"
    trace = run.trace
    if trace.get("model_key") != config.agent.model:
        return f"answered by {trace.get('model_key')}, not the primary model"
    if fallback_used(trace):  # S4-15: a fallback answer is not stored
        return f"answered by the fallback model {trace['fallback'].get('model_key')}"
    results = [r for step in trace.get("steps", []) for r in step.get("tool_results", [])]
    for result in results:
        if result.get("status") in TRANSIENT:
            return f"tool {result.get('name')}: {result.get('status')}"
        if result.get("name") == CREATE_REVIEW_TICKET:
            return "a review ticket call"
    if pending:
        return "a pending action"
    if (trace.get("memory") or {}).get("writes"):
        return "a memory write"
    return None


def cache_entry(run: AgentRun, trace_id: str, basis: dict) -> dict:
    """What a hit needs to answer again, and where it came from."""
    return {
        "answer": run.answer,
        "stop_reason": run.stop_reason,
        "partial": run.partial,
        "citations": run.citations,
        "guardrails": output_checks(run).model_dump(),
        "source_trace_id": trace_id,
        "stored_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "basis": basis,
    }


@dataclass
class AnswerCache:
    redis: Redis
    ttl_s: int

    async def get(self, key: str) -> dict | None:
        raw = await self.redis.get(key)
        if raw is None:
            return None
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return entry if isinstance(entry, dict) else None

    async def put(self, key: str, entry: dict) -> None:
        await self.redis.set(key, json.dumps(entry, ensure_ascii=False), ex=self.ttl_s)

    async def put_both(self, key: str, stale: str | None, stale_ttl_s: int, entry: dict) -> None:
        """The entry under its key and, when stale_ttl_s is above 0, under the stale key, in one
        transaction (S4-15)."""
        data = json.dumps(entry, ensure_ascii=False)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(key, data, ex=self.ttl_s)
            if stale is not None and stale_ttl_s > 0:
                pipe.set(stale, data, ex=stale_ttl_s)
            await pipe.execute()

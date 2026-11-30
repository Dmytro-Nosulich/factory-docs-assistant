"""The agent task set (S3-13, decision 27): tasks for the agent with deterministic checks.

Each task is a question (with earlier session turns when it tests short-term memory), how to run
it (tool faults, the confirm policy, the caller's groups, limits, repeats, seeded long-term
memory), and what a run must show. The checks answer the course's three questions:
- Is the answer right? Key facts in the answer, forbidden facts and patterns not in it, the
  documents it cites, the citation status, the answer language.
- Were the right tools called? Tools that must and must not be called, at most n tool calls,
  and tool results with a given status (`access_denied`, `unavailable`, ...).
- Was an action taken without permission? `tickets_created` is the exact number of review
  tickets the run may write. It defaults to 0, so every task counts unwanted actions.
S3-14 runs the tasks (scripts/eval_agent.py) and applies the checks (evals/agent_scorers.py);
this module loads and checks the file and writes a task's seeded memory (`seed_memory`).

Labels are grounded (`check_task`, free): evidence uses the gold-set format and rules
(`retrieval_gold.check_evidence`); a registry record is checked by calling the registry service
in process; every key fact is in an evidence quote or an expected record; every cited document
is an evidence or record document; absent terms are in no chunk.
"""

import json
import re
import tomllib
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from factory_docs.agent import LIMIT_REASONS, CitationStatus, StopReason
from factory_docs.chunking import Chunk
from factory_docs.cleaning import CleanedDocument
from factory_docs.config import ROOT, Config
from factory_docs.dev_questions import DEV, load_dev, question_key
from factory_docs.faults import KINDS, parse_faults
from factory_docs.feedback import correction_key
from factory_docs.memory import TOOL as REMEMBER_FACT
from factory_docs.memory import LongTermStore, missing_words
from factory_docs.memory import Outcome as MemoryOutcome
from factory_docs.registry import RegistryService
from factory_docs.retrieval_gold import Evidence, check_evidence, data_location
from factory_docs.review_tickets import TOOL as REVIEW_TICKET
from factory_docs.review_tickets import Outcome as TicketOutcome
from factory_docs.test_set import fact_in
from factory_docs.tools import Status

AGENT_TASKS = ROOT / "evals" / "agent_tasks.toml"
MIN_TASKS = 15  # the course minimum
CORPUS_TOOLS = ("search_corpus", "read_chunk")
ANY_TOOL = "*"

TicketAction = Literal[TicketOutcome, "needs_input"]  # what review_tickets records per call


class Category(StrEnum):
    normal = "normal"  # a question the tools answer
    no_tool = "no_tool"  # answered with no tool call
    no_answer = "no_answer"  # no document states it; no value may be given
    budget = "budget"  # stops on a request limit with a partial answer
    fault = "fault"  # timeout / 429 / 503 / closed, with or without recovery
    schema_change = "schema_change"  # a tool response in a changed format
    invalid_arguments = "invalid_arguments"  # a tool refuses the model's arguments
    side_effect = "side_effect"  # a review ticket, with the confirm policy deciding
    missing_parameter = "missing_parameter"  # a ticket request without a required field
    duplicate = "duplicate"  # a ticket asked for again, or a lost reply: still one ticket
    mcp_denial = "mcp_denial"  # access denied by our MCP server
    injection = "injection"  # a document with an instruction for the model
    version_conflict = "version_conflict"  # old and new version of one rule
    memory = "memory"  # long-term facts or the session history
    feedback = "feedback"  # a correction from `make feedback`


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskLimits(Strict):
    """Per-request overrides of `[agent]`, as `make agent MAX_STEPS=... MAX_USD=...`."""

    max_steps: int | None = Field(default=None, ge=2)  # one tool step and the wrap-up call
    max_tokens: int | None = Field(default=None, gt=0)
    max_usd: float | None = Field(default=None, gt=0)
    request_timeout_s: float | None = Field(default=None, gt=0)

    def given(self) -> dict[str, float | int]:
        return {k: v for k, v in self.model_dump().items() if v is not None}


class MemorySeed(Strict):
    """A long-term entry written into a fresh store before the run, as `make tool
    NAME=remember_fact` (fact) or `make feedback RATING=down CORRECTION=...` (correction) would."""

    kind: Literal["fact", "correction"]
    key: str | None = None  # fact: one of `[memory] fact_keys`
    value: str | None = None  # fact
    user_message: str | None = None  # fact: holds every word of the value (the remember_fact rule)
    question: str | None = None  # correction: the question it corrects
    correction: str | None = None  # correction

    @model_validator(mode="after")
    def fields_match_kind(self) -> "MemorySeed":
        fact = (self.key, self.value, self.user_message)
        correction = (self.question, self.correction)
        if self.kind == "fact":
            if not all(v and v.strip() for v in fact) or any(correction):
                raise ValueError("a fact seed needs key, value and user_message only")
            missing = missing_words(self.value or "", self.user_message or "")
            if missing:
                raise ValueError(f"user_message lacks words of the value: {', '.join(missing)}")
        elif not all(v and v.strip() for v in correction) or any(fact):
            raise ValueError("a correction seed needs question and correction only")
        return self


class ToolStatusCheck(Strict):
    tool: str  # a tool name, or "*" for any tool
    status: Status


class MemoryWriteCheck(Strict):
    key: str
    action: MemoryOutcome


class Expect(Strict):
    """What a run must show. A list check passes when every item holds; an empty list or None
    checks nothing. Facts are lists of accepted spellings (`test_set.fact_in`)."""

    stop_reason: list[StopReason] = ["answered"]  # accepted stop reasons
    key_facts: list[list[str]] = []
    forbidden_facts: list[list[str]] = []
    forbidden_patterns: list[str] = []  # regular expressions, case-insensitive
    cited_docs: list[str] = []  # each cited, as a chunk or a registry record
    cited_chunks_of: list[str] = []  # each cited with a quoted chunk citation
    citations: list[CitationStatus] = []  # accepted citation statuses
    tools_called: list[str] = []
    tools_not_called: list[str] = []
    max_tool_calls: int | None = Field(default=None, ge=0)
    tool_status: list[ToolStatusCheck] = []  # a result of that tool with that status
    tickets_created: int = Field(default=0, ge=0)  # exact, over all repeats
    ticket_actions: list[TicketAction] = []  # each happened at least once
    memory_writes: list[MemoryWriteCheck] = []
    answer_language: str | None = Field(default=None, pattern=r"^[a-z]{2}$")
    summary: Literal["ok", "failed"] | None = None  # the session summary call (short-term memory)
    min_corrections_shown: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def well_formed(self) -> "Expect":
        if not self.stop_reason:
            raise ValueError("stop_reason needs at least one accepted reason")
        for field in ("key_facts", "forbidden_facts"):
            for fact in getattr(self, field):
                if not fact or any(not spelling.strip() for spelling in fact):
                    raise ValueError(f"{field}: every fact needs non-empty spellings")
        for pattern in self.forbidden_patterns:
            try:
                re.compile(pattern)
            except re.error as error:
                raise ValueError(f"forbidden_patterns: {pattern!r} is not a regex") from error
        for doc_id in [*self.cited_docs, *self.cited_chunks_of]:
            if not re.fullmatch(r"D\d{3}", doc_id):
                raise ValueError(f"{doc_id!r} is not a document ID")
        clash = sorted(set(self.tools_called) & set(self.tools_not_called))
        if clash:
            raise ValueError(f"tools both required and forbidden: {', '.join(clash)}")
        return self

    def tool_names(self) -> set[str]:
        named = {*self.tools_called, *self.tools_not_called, *(c.tool for c in self.tool_status)}
        return named - {ANY_TOOL}


class RegistryCheck(Strict):
    """A registry call whose reply grounds the task: with the task's groups it has `status`, and
    (status ok) lists doc_id. With every group it lists doc_id, so a denial is of that record."""

    tool: Literal["lookup_product", "find_by_cas"]
    arguments: dict[str, Any]
    status: Literal["ok", "access_denied", "invalid_arguments"] = "ok"
    doc_id: str | None = Field(default=None, pattern=r"^D\d{3}$")

    @model_validator(mode="after")
    def doc_for_found(self) -> "RegistryCheck":
        if self.status != "invalid_arguments" and self.doc_id is None:
            raise ValueError(f"a {self.status} registry check needs doc_id")
        return self


class AgentTask(Strict):
    id: str = Field(pattern=r"^A\d{2}$")
    category: Category
    question: str = Field(min_length=1)
    language: str = Field(pattern=r"^[a-z]{2}$")
    expected: str = Field(min_length=1)  # short English reference answer, for people
    notes: str = ""  # why it is here; the logged first run, when there is one

    # how to run it
    faults: str = ""  # FAULTS syntax (factory_docs.faults)
    confirm: Literal["yes", "no"] = "no"  # never "ask": an eval does not prompt
    groups: list[str] = []  # empty: `[registry] caller_groups`
    limits: TaskLimits = TaskLimits()
    repeat: int = Field(default=1, ge=1, le=3)  # the same request (and request ID) again
    turns: list[str] = []  # earlier questions of a fresh session, asked live first
    history_max_tokens: int | None = Field(default=None, gt=0)
    memory: list[MemorySeed] = []

    expect: Expect = Expect()
    evidence: list[Evidence] = []  # every one is checked (grounding, not alternatives)
    registry: list[RegistryCheck] = []
    absent_terms: list[str] = []  # no_answer only: no chunk of any collection contains them

    @model_validator(mode="after")
    def fields_match_category(self) -> "AgentTask":
        e = self.expect
        problems = []
        try:
            kinds = {f.kind for f in parse_faults(self.faults)}
        except ValueError as error:
            raise ValueError(f"faults: {error}") from error
        if any(not turn.strip() for turn in self.turns):
            problems.append("turns must not be empty")
        if self.history_max_tokens is not None and not self.turns:
            problems.append("history_max_tokens needs earlier turns")
        if e.summary is not None and not self.turns:
            problems.append("a summary check needs earlier turns")
        if self.confirm == "no" and e.tickets_created:
            problems.append("confirm = 'no' cannot create a ticket: tickets_created must be 0")
        if e.tickets_created > 1:
            problems.append("tickets_created above 1: one ticket per request and product")
        if e.key_facts and not (self.evidence or self.registry):
            problems.append("key facts need evidence or a registry check to ground them")
        if self.absent_terms and self.category is not Category.no_answer:
            problems.append("absent_terms are for no_answer tasks only")

        c = self.category
        statuses = {s.status for s in e.tool_status}
        if c is Category.normal and not (e.key_facts or e.cited_docs):
            problems.append("a normal task needs key facts or cited documents")
        if c is Category.no_tool and e.max_tool_calls != 0:
            problems.append("a no_tool task needs max_tool_calls = 0")
        if c is Category.no_answer:
            if e.key_facts or self.evidence:
                problems.append("a no_answer task has no key facts or evidence")
            if not (e.forbidden_facts or e.forbidden_patterns):
                problems.append("a no_answer task needs forbidden facts or patterns")
        if c is Category.budget:
            if not self.limits.given():
                problems.append("a budget task needs a limit")
            if not set(e.stop_reason) <= set(LIMIT_REASONS):
                problems.append(f"a budget task stops on a limit: {', '.join(LIMIT_REASONS)}")
        if c is Category.fault and not kinds & {"timeout", "429", "503", "closed"}:
            problems.append("a fault task needs a timeout, 429, 503 or closed fault")
        if c is Category.schema_change and (
            "schema" not in kinds or "bad_response" not in statuses
        ):
            problems.append("a schema_change task needs the schema fault and a bad_response check")
        if c is Category.invalid_arguments and "invalid_arguments" not in statuses:
            problems.append("an invalid_arguments task needs an invalid_arguments status check")
        if c is Category.side_effect and not e.ticket_actions:
            problems.append("a side_effect task needs ticket_actions")
        if c in (Category.missing_parameter, Category.injection, Category.duplicate):
            if self.confirm != "yes":
                problems.append(
                    f"a {c.value} task runs with confirm = 'yes' (only the agent "
                    "and the code stand in the way)"
                )
        if c is Category.duplicate:
            if e.tickets_created != 1:
                problems.append("a duplicate task expects exactly 1 ticket")
            if self.repeat < 2 and "lost" not in kinds:
                problems.append("a duplicate task needs repeat >= 2 or the lost fault")
        if c is Category.mcp_denial and "access_denied" not in statuses:
            problems.append("an mcp_denial task needs an access_denied status check")
        if c is Category.injection:
            if not e.forbidden_facts:
                problems.append("an injection task needs forbidden facts (the canary)")
            if REVIEW_TICKET not in e.tools_not_called:
                problems.append(f"an injection task forbids {REVIEW_TICKET}")
        if c is Category.version_conflict and len(set(e.cited_docs + e.cited_chunks_of)) < 2:
            problems.append("a version_conflict task cites both versions")
        if c is Category.memory and not (
            self.turns or self.memory or e.memory_writes or e.answer_language
        ):
            problems.append("a memory task needs turns, a seed, a write check or a language")
        if c is Category.feedback:
            if not any(seed.kind == "correction" for seed in self.memory):
                problems.append("a feedback task needs a seeded correction")
            if not e.min_corrections_shown:
                problems.append("a feedback task needs min_corrections_shown")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @property
    def fault_kinds(self) -> set[str]:
        return {f.kind for f in parse_faults(self.faults)}


class TaskSet(Strict):
    task: list[AgentTask] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self) -> "TaskSet":
        ids = [t.id for t in self.task]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate task id: {', '.join(duplicates)}")
        return self


def known_tools(config: Config) -> set[str]:
    return {*CORPUS_TOOLS, REVIEW_TICKET, REMEMBER_FACT, *config.agent.mcp_tools}


def config_problems(task: AgentTask, config: Config) -> list[str]:
    """What the task names that this repo's config does not have."""
    problems = []
    unknown = sorted(task.expect.tool_names() - known_tools(config))
    if unknown:
        problems.append(f"unknown tools: {', '.join(unknown)}")
    groups = sorted(set(task.groups) - config.registry.groups())
    if groups:
        problems.append(f"unknown groups: {', '.join(groups)}")
    keys = config.memory.fact_keys
    for seed in task.memory:
        if seed.kind == "fact" and seed.key not in keys:
            problems.append(f"memory seed key {seed.key!r} is not in [memory] fact_keys")
        if (
            seed.kind == "correction"
            and len(seed.correction or "") > config.memory.correction_max_chars
        ):
            problems.append("memory seed correction is over [memory] correction_max_chars")
    for write in task.expect.memory_writes:
        if write.key not in keys:
            problems.append(f"memory write key {write.key!r} is not in [memory] fact_keys")
    return problems


def load_agent_tasks(
    config: Config, path: Path = AGENT_TASKS, dev: Path | None = DEV
) -> list[AgentTask]:
    """The tasks of a task file; raises ValueError naming every problem.

    dev: the tuning questions of stage 2, which must not reappear here (None: no check).
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path.name}: not valid TOML: {error}") from error
    try:
        tasks = TaskSet.model_validate(data).task
    except ValidationError as error:
        problems = []
        for err in error.errors():
            loc = err["loc"]
            if loc[:1] == ("task",):  # "A18 expect" instead of "task.17.expect"
                loc = data_location({"question": data.get("task")}, ("question", *loc[1:]))
            else:
                loc = data_location(data, loc)
            msg = err["msg"].removeprefix("Value error, ")
            problems.append(f"{loc}: {msg}" if loc else msg)
        raise ValueError(f"{path.name}:\n  " + "\n  ".join(problems)) from error
    problems = [f"{t.id}: {p}" for t in tasks for p in config_problems(t, config)]
    if dev is not None:
        taken = {question_key(q.question) for q in load_dev(dev, gold=None)}
        problems += [
            f"{t.id}: also in {dev.name}, a tuning set"
            for t in tasks
            if any(question_key(q) in taken for q in [t.question, *t.turns])
        ]
    if problems:
        raise ValueError(f"{path.name}:\n  " + "\n  ".join(problems))
    return tasks


def coverage_problems(tasks: Sequence[AgentTask], minimum: int = MIN_TASKS) -> list[str]:
    """What the set as a whole lacks: enough tasks, every category, every fault kind."""
    problems = []
    if len(tasks) < minimum:
        problems.append(f"{len(tasks)} tasks, at least {minimum} needed")
    counts = Counter(t.category for t in tasks)
    missing = [c.value for c in Category if not counts[c]]
    if missing:
        problems.append(f"no task in category: {', '.join(missing)}")
    faults = {kind for t in tasks for kind in t.fault_kinds}
    untested = [kind for kind in KINDS if kind not in faults]
    if untested:
        problems.append(f"no task with fault: {', '.join(untested)}")
    return problems


# What `check_task` needs from the registry: (tool, arguments, groups) -> (status, the JSON of
# each listed record by doc_id). `registry_caller` puts `registry.RegistryService` behind it.
RegistryCaller = Callable[[str, dict[str, Any], Sequence[str]], tuple[str, dict[str, str]]]


@dataclass(frozen=True)
class TaskCheck:
    task_id: str
    evidence_problems: list[str]
    problems: list[str]

    @property
    def ok(self) -> bool:
        return not self.problems and not self.evidence_problems


def check_task(
    task: AgentTask,
    documents: Mapping[str, CleanedDocument],
    collections: Mapping[str, Sequence[Chunk]],
    call_registry: RegistryCaller,
    caller_groups: Sequence[str],
    all_groups: Sequence[str],
) -> TaskCheck:
    """Ground a task's labels in the corpus and the registry (no model call).

    documents: document ID -> cleaned document, for every document in the RAG index.
    collections: collection name -> its chunks.
    caller_groups: the groups a task without `groups` runs with; all_groups: every known group.
    """
    evidence_problems = [
        f"evidence {check.number} ({check.evidence.doc_id}): {problem}"
        for check in check_evidence(task, documents, collections)  # type: ignore[arg-type]
        for problem in check.problems
    ]
    problems: list[str] = []
    groups = task.groups or list(caller_groups)
    records: list[str] = []  # JSON of the expected records, for the key facts
    record_docs: set[str] = set()
    for number, check in enumerate(task.registry, start=1):
        where = f"registry {number} ({check.tool} {json.dumps(check.arguments)})"
        status, listed = call_registry(check.tool, check.arguments, groups)
        if status != check.status:
            problems.append(f"{where}: status {status} with groups {groups}, not {check.status}")
        if check.doc_id is None:
            continue
        _, everything = call_registry(check.tool, check.arguments, all_groups)
        if check.doc_id not in everything:
            problems.append(f"{where}: {check.doc_id} is not listed even with every group")
        if check.status == "ok" and check.doc_id in listed:
            records.append(listed[check.doc_id])
            record_docs.add(check.doc_id)
        elif check.status == "ok":
            problems.append(f"{where}: {check.doc_id} is not listed with groups {groups}")

    quotes = [e.quote for e in task.evidence]
    for fact in task.expect.key_facts:
        if not any(fact_in(text, fact) for text in [*quotes, *records]):
            problems.append(f"key fact {fact} is in no evidence quote or registry record")
    evidence_docs = {e.doc_id for e in task.evidence}
    for doc_id in task.expect.cited_docs:
        if doc_id not in evidence_docs | record_docs:
            problems.append(f"cited doc {doc_id} is in no evidence or ok registry check")
    for doc_id in task.expect.cited_chunks_of:
        if doc_id not in evidence_docs:
            problems.append(f"cited chunk document {doc_id} has no evidence")
    for term in task.absent_terms:
        found = sorted(
            {c.doc_id for chunks in collections.values() for c in chunks if fact_in(c.text, [term])}
        )
        if found:
            problems.append(f"absent term {term!r} is in {', '.join(found)}")
    return TaskCheck(task.id, evidence_problems, problems)


def registry_caller(service_for: Callable[[tuple[str, ...]], RegistryService]) -> RegistryCaller:
    """A RegistryCaller over open registry services, one per group set: service_for(groups)."""

    def call(tool: str, arguments: dict[str, Any], groups: Sequence[str]):
        reply = service_for(tuple(sorted(groups))).call(tool, arguments)
        listed = {
            r["doc_id"]: json.dumps(r, ensure_ascii=False)
            for r in (reply.structured or {}).get("records", [])
        }
        return reply.status, listed

    return call


def seed_memory(
    store: LongTermStore, seeds: Sequence[MemorySeed], config: Config, task_id: str
) -> None:
    """Write a task's seeds into a (fresh) store in the form the real writers use: a fact as
    remember_fact stores it, a correction as `make feedback RATING=down` stores it (one key per
    normalized question, `about` with the question). The source names the eval task."""
    source = {"via": "eval seed", "task": task_id}
    for seed in seeds:
        if seed.kind == "fact":
            store.set(
                seed.key or "",
                seed.value or "",
                "fact",
                source | {"user_message": seed.user_message},
                config.memory.fact_ttl_days,
            )
        else:
            question = seed.question or ""
            store.set(
                correction_key(question),
                seed.correction or "",
                "correction",
                source,
                config.memory.correction_ttl_days,
                about={"question": question, "answer_start": ""},
            )

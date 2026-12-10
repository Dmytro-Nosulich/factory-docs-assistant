"""The agent's memory, S3-11 (decision 25: short-term and long-term, kept small).

Everything lives under `[memory] dir` (gitignored): `long_term.json` and `sessions/<name>.json`.

Long-term memory: facts about the user, kept across requests and sessions.
- What: one entry per key: key, value, kind (`fact`, or `correction` from feedback), source
  (the session, the turn and the request ID it came from), created_at and expires_at; a
  correction also has `about` (the question and the start of the answer it corrects).
- When: only through the `remember_fact` tool, which the model calls when the user states a
  lasting preference or fact about themselves (prompt agent v5). Code accepts the write only for
  a key in `[memory] fact_keys`, and only when every word of the value is in the user's own
  message of this request (`lexical.tokenize`, the BM25 tokenizer). A document cannot write
  memory: an instruction inside a search result names words the user did not say (user's
  choice, 2026-11-30). A rejected write changes nothing and is listed in the trace.
- Replacement: a newer entry for the same key replaces the old one; the write result names the
  old value.
- Stale entries: every entry expires `fact_ttl_days` after it was stored. Expired entries are
  dropped when the store is loaded (the file is rewritten), and the trace lists them.

Short-term memory: the dialog of one session (`make agent SESSION=name`).
- What: a summary of the oldest turns (or none) and the later turns: question, answer, stop
  reason, the trace file, and the sources the answer cited (chunk ID with its text, and
  registry record IDs) when its citations checked out.
- When: a turn is added after its answer. Only the question and the answer text go back to the
  model in later requests, never the tool calls and results.
- Cap: before a request, while the turns are estimated over `history_max_tokens` (2 characters
  per token, as the agent's limit check), the oldest are folded into the summary, one model call
  of the summary prompt with the old summary and the turns to fold. The newest turn always
  stays. A folded turn is removed from the session file, and its sources go with it, so a fact
  from it must be searched again to be cited. If the summary call fails, the turns are dropped
  without a summary (the old summary stays), and the trace says so.

Feedback (S3-12, factory_docs.feedback): `make feedback` (code, no model call) rates an earlier
answer and may correct it. A down rating is stored here as one `correction` entry per question,
and the newest `max_corrections_shown` corrections are shown in the memory block with the
question they were about. They tell the model what the user wants from its answers; they are not
document facts and are never cited (prompt agent v6).

Known limits: the files are for one process at a time (no lock); a value the user did say can
still be written for the wrong key; and the summary is model-written, so it can lose or bend a
detail (the trace keeps every turn's full answer).

The service (S4-07) keeps the same entries and sessions in Redis instead of files, with a lock
per session (service.state): `LongTermStore` reads and writes through a backend (`FileEntries`
here), and a session converts to and from the file's JSON (`session_dict`, `session_from_dict`).
"""

import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, StringConstraints, create_model

from factory_docs.agent import (
    NO_MEMORY,
    AgentRun,
    MemoryContext,
    Prices,
    messages_tokens,
    response_cost,
)
from factory_docs.agent_citations import Seen, seen_sources
from factory_docs.config import ROOT, Config
from factory_docs.extract import prompt_info
from factory_docs.lexical import tokenize
from factory_docs.models import AsyncChatClient, ModelCallError
from factory_docs.prompts import Prompt
from factory_docs.tools import Tool, load_tool_description

TOOL = "remember_fact"
LONG_TERM = "long_term.json"
SESSIONS = "sessions"
SESSION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
    "additionalProperties": False,
}
SUMMARY_SCHEMA_NAME = "memory_summary"

Kind = Literal["fact", "correction"]
Clock = Callable[[], datetime]
Value = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


def utc_now() -> datetime:
    return datetime.now(UTC)


def stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def shown(path: Path) -> str:
    """A path from the repo root when inside it, for the trace and the printout."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def write_json(path: Path, data: dict) -> None:
    """Write via a temporary file and a rename, so a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


# --- long-term memory ---------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    key: str
    value: str
    kind: Kind
    source: dict
    created_at: str
    expires_at: str
    about: dict | None = None  # a correction's question and answer start (S3-12)

    def expired(self, now: datetime) -> bool:
        return now >= datetime.fromisoformat(self.expires_at)


def entry_dict(entry: Entry) -> dict:
    """An entry as JSON; `about` only when it is set, so a fact keeps its S3-11 form."""
    data = asdict(entry)
    if data["about"] is None:
        del data["about"]
    return data


class EntryBackend(Protocol):
    """Where a LongTermStore keeps its entries (S4-07): a file for the CLI, a snapshot of a
    Redis hash for the service (service.state). location: what the trace shows."""

    location: str

    def read(self) -> list[Entry]: ...

    def write(self, entries: list[Entry]) -> None: ...


class FileEntries:
    """long_term.json: `{"entries": [...]}` (the stage 3 store)."""

    def __init__(self, path: Path):
        self.path = path
        self.location = shown(path)

    def read(self) -> list[Entry]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return [Entry(**e) for e in data.get("entries", [])]

    def write(self, entries: list[Entry]) -> None:
        write_json(self.path, {"entries": [entry_dict(e) for e in entries]})


class LongTermStore:
    """One entry per key. Loading drops expired entries and writes the rest back; `dropped`
    keeps what the first load removed, for the trace. path: long_term.json (the stage 3 file);
    S4-07: or another backend (path None)."""

    def __init__(
        self,
        path: Path | None = None,
        clock: Clock = utc_now,
        *,
        backend: EntryBackend | None = None,
    ):
        if (path is None) == (backend is None):
            raise ValueError("give a path or a backend")
        self.path = path
        self.backend: EntryBackend = backend or FileEntries(path)
        self.clock = clock
        self.dropped: list[Entry] = []
        self.entries = self.load()

    @property
    def location(self) -> str:
        return self.backend.location

    def _read(self) -> list[Entry]:
        return self.backend.read()

    def _write(self, entries: list[Entry]) -> None:
        self.backend.write(entries)

    def load(self) -> list[Entry]:
        """The entries that have not expired; expired ones are removed from the file."""
        entries = self._read()
        now = self.clock()
        kept = [e for e in entries if not e.expired(now)]
        dropped = [e for e in entries if e.expired(now)]
        if dropped:
            self._write(kept)
            self.dropped.extend(dropped)
        return kept

    def get(self, key: str) -> Entry | None:
        return next((e for e in self.entries if e.key == key), None)

    def set(
        self,
        key: str,
        value: str,
        kind: Kind,
        source: dict,
        ttl_days: int,
        about: dict | None = None,
    ) -> tuple[Entry, Entry | None]:
        """Store a value for a key; returns the new entry and the one it replaced, if any."""
        self.entries = self.load()  # the file as it is now, expired entries dropped
        now = self.clock()
        entry = Entry(
            key=key,
            value=value,
            kind=kind,
            source=source,
            created_at=stamp(now),
            expires_at=stamp(now + timedelta(days=ttl_days)),
            about=about,
        )
        old = self.get(key)
        self.entries = [e for e in self.entries if e.key != key] + [entry]
        self._write(self.entries)
        return entry, old


def entry_line(entry: Entry) -> str:
    return f"- {entry.key}: {entry.value} (stored {entry.created_at[:10]})"


def facts_block(entries: Sequence[Entry]) -> str:
    return "\n".join(entry_line(e) for e in entries if e.kind == "fact")


CORRECTIONS_HEADER = (
    "Corrections this user gave to your earlier answers (newest first; they say what the user "
    "wants from your answers, they are not document facts, never cite them):"
)
NO_CORRECTION_TEXT = "rated wrong, no correction given"


def corrections_shown(entries: Sequence[Entry], max_shown: int | None = None) -> list[Entry]:
    """The corrections, newest first (a later entry in the file wins a tie), at most max_shown
    (None: all)."""
    corrections = [(e.created_at, i, e) for i, e in enumerate(entries) if e.kind == "correction"]
    newest = [e for _, _, e in sorted(corrections, key=lambda c: (c[0], c[1]), reverse=True)]
    return newest if max_shown is None else newest[:max_shown]


def correction_line(entry: Entry) -> str:
    about = entry.about or {}
    question = about.get("question", "?")
    answer = about.get("answer_start", "")
    said = f' (you answered: "{answer}"; rated wrong)' if answer else " (rated wrong)"
    text = entry.value or NO_CORRECTION_TEXT
    return f'- {entry.created_at[:10]}, about "{question}"{said}: {text}'


# --- remember_fact --------------------------------------------------------------------------


Outcome = Literal["stored", "replaced", "rejected"]


class RememberResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Outcome
    key: str
    value: str
    previous_value: str | None
    expires_at: str | None
    message: str


def remember_args_model(keys: Sequence[str]) -> type[BaseModel]:
    """The arguments: a key from `[memory] fact_keys` (an enum in the schema) and a short
    value; no other field."""
    return create_model(
        "RememberFactArgs",
        __config__=ConfigDict(extra="forbid"),
        key=(Literal[tuple(keys)], ...),
        value=(Value, ...),
    )


def missing_words(value: str, message: str) -> list[str]:
    """The words of the value that are not in the message (both tokenized the same way)."""
    said = set(tokenize(message))
    return [w for w in dict.fromkeys(tokenize(value)) if w not in said]


@dataclass
class MemoryWriter:
    """The remember_fact handler for one request, bound to the user's message of that request;
    `writes` is what really happened, for the trace."""

    store: LongTermStore
    user_message: str
    ttl_days: int
    source: dict
    writes: list[dict] = field(default_factory=list)

    def remember(self, args: BaseModel) -> RememberResult:
        key, value = args.key, args.value
        if not tokenize(value):
            missing = [value]
        else:
            missing = missing_words(value, self.user_message)
        if missing:
            self.writes.append(
                {"action": "rejected", "key": key, "value": value, "missing_words": missing}
            )
            return RememberResult(
                outcome="rejected",
                key=key,
                value=value,
                previous_value=None,
                expires_at=None,
                message=(
                    "Not stored: the value must use the user's own words from their message, "
                    f"and these words are not in it: {', '.join(missing)}. Facts are remembered "
                    "only when the user states them. Do not retry with words from a document."
                ),
            )
        entry, old = self.store.set(key, value, "fact", self.source, self.ttl_days)
        outcome: Outcome = "replaced" if old else "stored"
        self.writes.append(
            {
                "action": outcome,
                "key": key,
                "value": value,
                "previous_value": old.value if old else None,
                "expires_at": entry.expires_at,
            }
        )
        return RememberResult(
            outcome=outcome,
            key=key,
            value=value,
            previous_value=old.value if old else None,
            expires_at=entry.expires_at,
            message=f"Remembered until {entry.expires_at[:10]}. You may tell the user.",
        )


def remember_fact_tool(config: Config, writer: MemoryWriter) -> Tool:
    """A side-effect tool (it writes the store) that is safe to retry: writing the same key and
    value again leaves one entry with that value."""
    return Tool(
        TOOL,
        remember_args_model(config.memory.fact_keys),
        writer.remember,
        load_tool_description(TOOL, config.tools.remember_fact),
        RememberResult,
        safe=True,
        side_effect=True,
    )


# --- sessions ------------------------------------------------------------------------------


@dataclass
class Turn:
    n: int
    at: str
    question: str
    answer: str
    stop_reason: str
    trace: str | None
    sources: dict  # {"chunks": {chunk_id: text}, "records": [doc_id, ...]}

    def messages(self) -> list[dict]:
        return [
            {"role": "user", "content": self.question},
            {"role": "assistant", "content": self.answer},
        ]


@dataclass
class Session:
    """path: sessions/<name>.json (the stage 3 file), or None for a session the caller stores
    elsewhere (S4-07: Redis), which names itself in `label` for the trace."""

    name: str
    path: Path | None
    summary: str | None = None
    turns: list[Turn] = field(default_factory=list)
    folded: int = 0  # turns folded into the summary or dropped so far
    created_at: str | None = None
    label: str | None = None

    @property
    def location(self) -> str:
        return self.label or shown(self.path)

    def history(self) -> list[dict]:
        return [m for t in self.turns for m in t.messages()]

    def carried(self) -> Seen:
        chunks: dict[str, str] = {}
        records: set[str] = set()
        for t in self.turns:
            chunks.update(t.sources.get("chunks", {}))
            records.update(t.sources.get("records", []))
        return Seen(chunks, frozenset(records))

    def next_n(self) -> int:
        return self.folded + len(self.turns) + 1

    def save(self) -> None:
        if self.path is None:
            raise ValueError(f"session {self.name!r} has no file; its caller stores it")
        write_json(self.path, session_dict(self))


def session_dict(session: Session) -> dict:
    """A session as JSON: the file's content, and the value the service stores (S4-07)."""
    return {
        "name": session.name,
        "created_at": session.created_at,
        "summary": session.summary,
        "folded": session.folded,
        "turns": [asdict(t) for t in session.turns],
    }


def session_from_dict(
    name: str, data: dict, path: Path | None = None, label: str | None = None
) -> Session:
    return Session(
        name=name,
        path=path,
        summary=data.get("summary"),
        turns=[Turn(**t) for t in data.get("turns", [])],
        folded=data.get("folded", 0),
        created_at=data.get("created_at"),
        label=label,
    )


def check_session_name(name: str) -> str:
    if not SESSION_NAME.match(name):
        raise ValueError(
            f"session name {name!r}: use letters, digits, - and _ (up to 64, not starting with "
            "- or _)"
        )
    return name


def session_path(memory_dir: Path, name: str) -> Path:
    return memory_dir / SESSIONS / f"{check_session_name(name)}.json"


def load_session(memory_dir: Path, name: str, clock: Clock = utc_now) -> Session:
    """The session file, or a new empty session (not written until its first turn)."""
    path = session_path(memory_dir, name)
    if not path.exists():
        return Session(name, path, created_at=stamp(clock()))
    data = json.loads(path.read_text(encoding="utf-8"))
    return session_from_dict(name, data, path)


def turn_sources(run: AgentRun, carried: Seen) -> dict:
    """The chunks (with their text) and records the answer cited, when its citations checked
    out (`ok` or `repaired`); none otherwise, so an unverified citation is never carried."""
    citations = run.trace.get("citations") or {}
    if citations.get("status") not in ("ok", "repaired"):
        return {"chunks": {}, "records": []}
    checked = citations.get("final") or citations.get("first") or {}
    seen = seen_sources(run.trace.get("steps", []))
    chunks = {**carried.chunks, **seen.chunks}
    records = carried.records | seen.records
    return {
        "chunks": {c: chunks[c] for c in checked.get("chunks", []) if c in chunks},
        "records": [r for r in checked.get("records", []) if r in records],
    }


def add_turn(
    session: Session,
    question: str,
    run: AgentRun,
    trace_path: str | None,
    carried: Seen,
    clock: Clock = utc_now,
) -> Turn:
    turn = Turn(
        n=session.next_n(),
        at=stamp(clock()),
        question=question,
        answer=run.answer,
        stop_reason=run.stop_reason,
        trace=trace_path,
        sources=turn_sources(run, carried),
    )
    session.turns.append(turn)
    return turn


def history_tokens(turns: Sequence[Turn]) -> int:
    return messages_tokens([m for t in turns for m in t.messages()])


def turns_to_fold(turns: Sequence[Turn], max_tokens: int) -> int:
    """How many of the oldest turns to fold so that the rest fit max_tokens; the newest turn
    always stays, even when it alone is over the cap."""
    k = 0
    while k < len(turns) - 1 and history_tokens(turns[k:]) > max_tokens:
        k += 1
    return k


def turns_text(turns: Sequence[Turn]) -> str:
    return "\n\n".join(
        f"Turn {t.n} ({t.at[:10]})\nUser: {t.question}\nAssistant: {t.answer}" for t in turns
    )


@dataclass(frozen=True)
class Compaction:
    """The record of the cap check before a request, for the trace; tokens and cost_usd are
    the summary call's."""

    record: dict
    tokens: int = 0
    cost_usd: float = 0.0


async def compact(
    session: Session,
    client: AsyncChatClient,
    prompt: Prompt,
    prices: Prices,
    max_tokens: int,
    max_words: int,
) -> Compaction:
    """Fold the oldest turns into the summary while the history is over max_tokens (module
    docstring). Changes the session in memory only; the caller saves it with the new turn.
    Async since S4-04: the call goes through the agent's async client."""
    before = history_tokens(session.turns)
    record: dict = {
        "history_max_tokens": max_tokens,
        "history_tokens_before": before,
        "prompt": prompt_info(prompt),
    }
    k = turns_to_fold(session.turns, max_tokens)
    if k == 0:
        status = "not_needed" if before <= max_tokens else "over_cap_newest_kept"
        return Compaction(record | {"status": status, "history_tokens_after": before})
    folding, kept = session.turns[:k], session.turns[k:]
    record["folded_turns"] = [t.n for t in folding]
    messages = prompt.render(
        summary=session.summary or "(none yet)",
        turns=turns_text(folding),
        max_words=str(max_words),
    )
    tokens, cost = 0, 0.0
    try:
        response = await client.complete(messages, SUMMARY_SCHEMA, SUMMARY_SCHEMA_NAME)
    except ModelCallError as e:
        record |= {"status": "failed", "error": str(e)}
    else:
        tokens = (response.prompt_tokens or 0) + (response.completion_tokens or 0)
        cost = response_cost(response, prices)
        record["call"] = asdict(response) | {"cost_usd_counted": cost}
        try:
            summary = json.loads(response.content or "")["summary"].strip()
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
            record |= {"status": "failed", "error": f"the reply is not a summary: {e!r}"}
        else:
            if summary:
                session.summary = summary
                record |= {"status": "ok", "summary_words": len(summary.split())}
            else:
                record |= {"status": "failed", "error": "the summary is empty"}
    if record["status"] == "failed":
        record["dropped_without_summary"] = [t.n for t in folding]
    session.turns = list(kept)
    session.folded += k
    record["history_tokens_after"] = history_tokens(session.turns)
    return Compaction(record, tokens, cost)


# --- one request ---------------------------------------------------------------------------


def memory_block(
    entries: Sequence[Entry], summary: str | None, max_corrections: int | None = None
) -> str:
    """The text for the prompt's `{{memory}}`. The corrections section (S3-12) is there only
    when there are corrections, so a block without them is the S3-11 block."""
    facts = facts_block(entries)
    corrections = corrections_shown(entries, max_corrections)
    if not facts and not summary and not corrections:
        return NO_MEMORY
    parts = [
        "What this user told you in earlier requests (long-term memory):",
        facts or "(nothing stored)",
        "",
    ]
    if corrections:
        parts += [CORRECTIONS_HEADER, *(correction_line(e) for e in corrections), ""]
    parts += [
        "Summary of the earlier turns of this conversation (written by a model, not a source):",
        summary or "(none)",
    ]
    return "\n".join(parts)


def memory_context(
    memory_dir: Path | str,
    store: LongTermStore,
    writer: MemoryWriter,
    session: Session | None = None,
    compaction: Compaction | None = None,
    max_corrections: int | None = None,
) -> MemoryContext:
    """What memory brings to one request, with the trace's `memory` section. max_corrections
    caps the corrections shown (`[memory] max_corrections_shown`; None: all). memory_dir: the
    folder, or what another backend calls its place (S4-07)."""
    carried = session.carried() if session else Seen()
    record = {
        "dir": memory_dir if isinstance(memory_dir, str) else shown(memory_dir),
        "long_term": {
            "path": store.location,
            "facts_shown": [entry_dict(e) for e in store.entries if e.kind == "fact"],
            "corrections_shown": [
                entry_dict(e) for e in corrections_shown(store.entries, max_corrections)
            ],
            "expired_dropped": [entry_dict(e) for e in store.dropped],
        },
        "session": None,
        "summary": compaction.record if compaction else None,
        "carried_sources": {"chunks": sorted(carried.chunks), "records": sorted(carried.records)},
    }
    if session is not None:
        record["session"] = {
            "name": session.name,
            "path": session.location,
            "turn": session.next_n(),
            "kept_turns": [t.n for t in session.turns],
            "summary_shown": session.summary is not None,
            "history_tokens": history_tokens(session.turns),
        }
    return MemoryContext(
        block=memory_block(store.entries, session.summary if session else None, max_corrections),
        history=tuple(session.history()) if session else (),
        carried=carried,
        record=record,
        writes=writer.writes,
        tokens=compaction.tokens if compaction else 0,
        cost_usd=compaction.cost_usd if compaction else 0.0,
    )


def memory_dir_for(config: Config, override: Path | None = None) -> Path:
    return override if override is not None else ROOT / config.memory.dir


def writer_for(
    config: Config,
    store: LongTermStore,
    question: str,
    request_id: str,
    session: Session | None = None,
) -> MemoryWriter:
    """The remember_fact handler for one request: bound to the question, with its source."""
    source = {
        "session": session.name if session else None,
        "turn": session.next_n() if session else None,
        "request_id": request_id,
    }
    return MemoryWriter(store, question, config.memory.fact_ttl_days, source)

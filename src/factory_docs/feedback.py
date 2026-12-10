"""User feedback, S3-12 (decision 25: feedback goes to the long-term store).

`make feedback` rates one earlier answer, up or down, and a down rating may carry a correction
in the user's words. It is code, with no model call and no model tool, so only the user writes
feedback: a document or a tool result cannot (user's choice, 2026-11-30).

- Target: the newest kept turn of a session (or turn n), or the trace file of one request; it
  gives the question and the answer. A turn folded into the session summary is gone, so it
  cannot be rated.
- Log: every rating is appended to `[memory] dir`/feedback.jsonl (gitignored), with the time,
  the rating, the correction, the target, the question, the start of the answer and what was
  stored. It is the audit trail, and the place to find task candidates for the task set.
- Memory: a down rating becomes one long-term entry of kind `correction` (factory_docs.memory),
  keyed by the question with case, punctuation and spacing ignored (`lexical.tokenize`). A newer
  correction for the same question replaces the old one, and it expires after
  `[memory] correction_ttl_days`. A down rating with no text is stored too ("rated wrong").
- An up rating is logged only: it changes nothing the model sees, so it cannot remove a
  correction that worked.

How the agent uses a correction is the prompt's part (agent v6, user's choice): it follows what
the correction asks about the product, the source, the content or the form, checks any fact in
it with the tools, answers from the documents when they disagree and says so, and never cites
the correction.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from factory_docs.config import ROOT, Config
from factory_docs.lexical import tokenize
from factory_docs.memory import Clock, LongTermStore, Session, load_session, shown, stamp, utc_now

LOG = "feedback.jsonl"
RATINGS = ("up", "down")
ANSWER_START_CHARS = 160  # how much of the rated answer the entry and the log keep
Rating = Literal["up", "down"]


class FeedbackError(ValueError):
    """Feedback that cannot be recorded; the message says why."""


class TargetNotFound(FeedbackError):
    """The session, turn or trace to rate does not exist (the API answers 404, S4-07)."""


@dataclass(frozen=True)
class Target:
    """The answer being rated, and where it came from."""

    question: str
    answer: str
    source: dict  # {"session", "turn", "trace", "request_id"}


def one_line(text: str, limit: int) -> str:
    """Whitespace collapsed, cut to limit characters with an ellipsis."""
    flat = re.sub(r"\s+", " ", text).strip()
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def session_target(memory_dir: Path, name: str, turn: int | None = None) -> Target:
    """The newest kept turn of a session file, or turn `turn`."""
    session = load_session(memory_dir, name)
    if not session.path.exists() or not session.turns:
        raise TargetNotFound(f"session {name!r} has no turns to rate ({shown(session.path)})")
    return turn_target(session, turn)


def turn_target(session: Session, turn: int | None = None) -> Target:
    """The newest kept turn of a loaded session, or turn `turn` (S4-07: the service loads it
    from Redis)."""
    name = session.name
    if not session.turns:
        raise TargetNotFound(f"session {name!r} has no turns to rate")
    if turn is None:
        chosen = session.turns[-1]
    else:
        chosen = next((t for t in session.turns if t.n == turn), None)
        if chosen is None:
            kept = [t.n for t in session.turns]
            if 1 <= turn <= session.folded:
                raise TargetNotFound(
                    f"turn {turn} of session {name!r} was folded into the summary, so its answer "
                    f"is no longer stored; kept turns: {kept}"
                )
            raise TargetNotFound(f"session {name!r} has no turn {turn}; kept turns: {kept}")
    request_id = None
    if chosen.trace and (ROOT / chosen.trace).exists():
        request_id = json.loads((ROOT / chosen.trace).read_text(encoding="utf-8")).get("request_id")
    return Target(
        chosen.question,
        chosen.answer,
        {"session": name, "turn": chosen.n, "trace": chosen.trace, "request_id": request_id},
    )


TRACE_KINDS = ("agent_trace", "agent_trace_cached")


def trace_target(path: Path) -> Target:
    """The question and the answer of one request, from its trace file: an agent trace, or the
    trace of an answer served from the service's cache (S4-08)."""
    if not path.exists():
        raise TargetNotFound(f"no trace file {path}")
    try:
        trace = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise FeedbackError(f"{path} is not JSON: {e}") from e
    if not isinstance(trace, dict) or trace.get("kind") not in TRACE_KINDS:
        raise FeedbackError(f"{path} is not an agent trace")
    session = (trace.get("memory") or {}).get("session") or {}
    return Target(
        trace["question"],
        trace.get("answer") or "",
        {
            "session": session.get("name"),
            "turn": session.get("turn"),
            "trace": shown(path),
            "request_id": trace.get("request_id"),
        },
    )


def correction_key(question: str) -> str:
    """One key per question, with case, punctuation and spacing ignored."""
    words = tokenize(question) or [question.strip().casefold()]
    digest = hashlib.sha256(" ".join(words).encode("utf-8")).hexdigest()[:12]
    return f"correction:{digest}"


def check_feedback(rating: str, correction: str | None, max_chars: int) -> str | None:
    """The correction text (stripped, None when empty), or FeedbackError."""
    if rating not in RATINGS:
        raise FeedbackError(f"rating must be one of {', '.join(RATINGS)}, not {rating!r}")
    text = (correction or "").strip() or None
    if text and rating != "down":
        raise FeedbackError("a correction goes with RATING=down")
    if text and len(text) > max_chars:
        raise FeedbackError(f"the correction has {len(text)} characters; at most {max_chars}")
    return text


def record_feedback(
    store: LongTermStore,
    log_path: Path,
    target: Target,
    rating: str,
    correction: str | None,
    config: Config,
    clock: Clock = utc_now,
    via: str = "make feedback",
) -> dict:
    """Log the rating and, for a down rating, store the correction; returns the log record.
    via: who recorded it, in the correction's source (S4-07: the API says `api:<key name>`)."""
    text = check_feedback(rating, correction, config.memory.correction_max_chars)
    answer_start = one_line(target.answer, ANSWER_START_CHARS)
    record = {
        "at": stamp(clock()),
        "rating": rating,
        "correction": text,
        "target": target.source,
        "question": target.question,
        "answer_start": answer_start,
        "stored": None,
    }
    if rating == "down":
        key = correction_key(target.question)
        entry, old = store.set(
            key,
            text or "",
            "correction",
            {"via": via, **target.source},
            config.memory.correction_ttl_days,
            about={"question": target.question, "answer_start": answer_start},
        )
        record["stored"] = {
            "action": "replaced" if old else "stored",
            "key": key,
            "expires_at": entry.expires_at,
            "previous_value": old.value if old else None,
        }
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record

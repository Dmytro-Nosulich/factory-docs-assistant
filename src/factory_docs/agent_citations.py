"""The agent's citations, checked in code, S3-09 (user's choice, 2026-11-29: inline quotes).

The agent answers in free text (prompt agent v3) and cites in square brackets:
- a document chunk with a quote copied from its text: `[D033-s-0012 "Flammpunkt: Nicht anwendbar"]`;
- an SDS registry record (S3-08) by its document ID: `[D038]`, or several: `[D001, D038]`.

`check_agent_citations` compares every citation with what the tools returned in this request
(`seen_sources`): a cited chunk must be in an `ok` tool result, and its quote must be in that
chunk's text, with the stage 2 rule (`answer.citation_error`: only whitespace is ignored). A
cited record must be in an `ok` registry result. A chunk ID written any other way (no quote,
several chunks in one bracket, a bare ID in the text) is an error too, so a citation that cannot
be checked is never counted as a good one.

Known limit: a statement with no citation at all is not found. Free text has no claims to count,
so the check covers what is cited, not what should have been.
"""

import json
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field

from factory_docs.answer import citation_error

# [D033-s-0012 "quote"]: the quote runs to the first closing quote mark that a `]` follows, so it
# may hold quote marks of its own. Straight or curly quote marks; a `:` before the quote is allowed.
CHUNK_CITATION = re.compile(r'\[(D\d{3}-s-\d{4})(?:\s*:?\s*["“](.*?)["”])?\]')
RECORD_CITATION = re.compile(r"\[(D\d{3}(?:\s*,\s*D\d{3})*)\]")
CHUNK_ID = re.compile(r"\bD\d{3}-s-\d{4}\b")
DOC_ID = re.compile(r"D\d{3}")
MISSING = "tool results of this request"


@dataclass(frozen=True)
class Seen:
    """What the tools returned in one request: chunk ID -> text, and the registry doc IDs."""

    chunks: dict[str, str] = field(default_factory=dict)
    records: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CitationCheck:
    chunks: list[str]  # cited chunk IDs, first use order
    records: list[str]  # cited registry records
    errors: list[str]  # empty: every citation checks out

    @property
    def cited(self) -> bool:
        return bool(self.chunks or self.records or self.errors)

    def summary(self) -> dict:
        return {"chunks": self.chunks, "records": self.records, "errors": self.errors}


def record_ids(result: dict) -> list[str]:
    """The doc IDs of the SDS registry records in one tool result (S3-08); empty for any other
    tool's result."""
    try:
        data = json.loads(result["content"])
    except json.JSONDecodeError:
        return []
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, list):
        return []
    ids = (r.get("doc_id") if isinstance(r, dict) else None for r in records)
    return [doc_id for doc_id in ids if isinstance(doc_id, str)]


def chunk_texts(data: object) -> Iterator[tuple[str, str]]:
    """Every (chunk_id, text) pair at any depth of a tool result: search hits and read_chunk
    chunks, neighbours included."""
    if isinstance(data, dict):
        chunk_id, text = data.get("chunk_id"), data.get("text")
        if isinstance(chunk_id, str) and isinstance(text, str):
            yield chunk_id, text
        for value in data.values():
            yield from chunk_texts(value)
    elif isinstance(data, list):
        for value in data:
            yield from chunk_texts(value)


def seen_sources(steps: Iterable[dict]) -> Seen:
    """The chunks and registry records in the `ok` tool results of a trace's steps."""
    chunks: dict[str, str] = {}
    records: set[str] = set()
    for step in steps:
        for result in step.get("tool_results", []):
            if result["status"] != "ok":
                continue
            try:
                data = json.loads(result["content"])
            except json.JSONDecodeError:
                continue
            chunks.update(chunk_texts(data))
            records.update(record_ids(result))
    return Seen(chunks, frozenset(records))


def check_agent_citations(answer: str, seen: Seen) -> CitationCheck:
    """Every citation in the answer, checked against what the tools returned (module docstring)."""
    chunks: list[str] = []
    records: list[str] = []
    errors: list[str] = []
    n = 0
    spans: list[tuple[int, int]] = []

    for match in CHUNK_CITATION.finditer(answer):
        n += 1
        spans.append(match.span())
        chunk_id, quote = match.group(1), match.group(2)
        where = f"citation {n} [{chunk_id}]"
        chunks.append(chunk_id)
        if quote is not None and CHUNK_ID.search(quote):
            errors.append(
                f'{where}: several chunks in one citation; write each as its own [chunk_id "quote"]'
            )
            continue
        if quote is None or not quote.strip():
            errors.append(f'{where}: no quote; write [{chunk_id} "words copied from the chunk"]')
            continue
        error = citation_error(where, chunk_id, quote, seen.chunks, MISSING)
        if error:
            errors.append(error)

    for match in RECORD_CITATION.finditer(answer):
        for doc_id in DOC_ID.findall(match.group(1)):
            n += 1
            records.append(doc_id)
            if doc_id not in seen.records:
                errors.append(
                    f"citation {n} [{doc_id}]: record {doc_id} is not in any SDS registry result "
                    f'of this request; cite a document chunk as [chunk_id "quote"] instead'
                )

    for match in CHUNK_ID.finditer(answer):
        if not any(start <= match.start() < end for start, end in spans):
            errors.append(
                f"chunk {match.group()} is named outside a citation; write each citation on "
                f'its own as [{match.group()} "words copied from the chunk"]'
            )

    return CitationCheck(
        list(dict.fromkeys(chunks)), list(dict.fromkeys(records)), list(dict.fromkeys(errors))
    )


def flag_line(errors: Sequence[str], shown: int = 5) -> str:
    """The line code adds under an answer whose citations failed after the repair (user's
    choice: flag, not reject)."""
    listed = "; ".join(errors[:shown])
    more = f"; and {len(errors) - shown} more" if len(errors) > shown else ""
    return f"Unverified citations (the check in code failed): {listed}{more}."

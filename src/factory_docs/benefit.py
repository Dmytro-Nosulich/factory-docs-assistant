"""The benefit comparison (S5-02): the assistant against a person answering by hand.

- `evals/benefit_set.toml`: 10 answerable questions in the test-set format (IDs B01, ...), drafted
  by Claude at the user's request. `load_benefit_set` validates them and checks that no question
  and no evidence quote repeats one of the other eval sets; `check_question` from `test_set`
  grounds the labels in the corpus.
- `sheet`: the questions only, for the person who times themselves before seeing the labels.
- `evals/manual_baseline.toml`: the person's times (in minutes, as the user recorded them) and
  answers, filled in by hand. A row with `minutes = 0` is not timed yet.

Rules: docs/METRICS.md, "Benefit (stage 5)".
"""

import tomllib
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from factory_docs.agent_tasks import AGENT_TASKS
from factory_docs.config import ROOT
from factory_docs.dev_questions import DEV, question_key
from factory_docs.retrieval_gold import GOLD, data_location, normalize
from factory_docs.test_set import TEST_SET, Category, TestQuestion

BENEFIT_SET = ROOT / "evals" / "benefit_set.toml"
MANUAL = ROOT / "evals" / "manual_baseline.toml"
OTHER_SETS = (TEST_SET, DEV, GOLD, AGENT_TASKS)


class BenefitQuestion(TestQuestion):
    __test__ = False

    id: str = Field(pattern=r"^B\d{2}$")

    @model_validator(mode="after")
    def answerable_only(self) -> "BenefitQuestion":
        if self.category is not Category.answerable:
            raise ValueError("a benefit question must be answerable")
        return self


class BenefitSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: list[BenefitQuestion] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self) -> "BenefitSet":
        ids = [q.id for q in self.question]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate question id: {', '.join(duplicates)}")
        return self


def read_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path.name}: not valid TOML: {error}") from error


def walk(data: object) -> Iterator[dict]:
    """Every table in a TOML document, nested ones included."""
    if isinstance(data, dict):
        yield data
        for value in data.values():
            yield from walk(value)
    elif isinstance(data, list):
        for value in data:
            yield from walk(value)


def used_elsewhere(paths: Iterable[Path] = OTHER_SETS) -> tuple[dict[str, str], dict[tuple, str]]:
    """Question texts (normalized) and evidence (document, normalized quote) of the other eval
    sets, each mapped to the file that has it."""
    texts: dict[str, str] = {}
    quotes: dict[tuple, str] = {}
    for path in paths:
        for table in walk(read_toml(path)):
            if isinstance(table.get("question"), str):
                texts.setdefault(question_key(table["question"]), path.name)
            if "doc_id" in table and "quote" in table:
                key = (table["doc_id"], normalize(table["quote"]).casefold())
                quotes.setdefault(key, path.name)
    return texts, quotes


def load_benefit_set(
    path: Path = BENEFIT_SET, others: Sequence[Path] | None = OTHER_SETS
) -> list[BenefitQuestion]:
    """The benefit questions; raises ValueError naming every problem. others: eval sets whose
    questions and evidence quotes must not reappear here (None: no check)."""
    data = read_toml(path)
    try:
        questions = BenefitSet.model_validate(data).question
    except ValidationError as error:
        problems = []
        for err in error.errors():
            loc = data_location(data, err["loc"])
            problems.append(f"{loc}: {err['msg']}" if loc else err["msg"])
        raise ValueError(f"{path.name}:\n  " + "\n  ".join(problems)) from error
    if others is not None:
        texts, quotes = used_elsewhere(others)
        problems = []
        for q in questions:
            if question_key(q.question) in texts:
                problems.append(f"{q.id}: question also in {texts[question_key(q.question)]}")
            for e in q.evidence:
                key = (e.doc_id, normalize(e.quote).casefold())
                if key in quotes:
                    problems.append(f"{q.id}: evidence {e.doc_id} quote also in {quotes[key]}")
        if problems:
            raise ValueError(f"{path.name}: not held out:\n  " + "\n  ".join(problems))
    return questions


def sheet(questions: Sequence[BenefitQuestion], max_seconds: int) -> str:
    """The timing sheet: the questions and the rules, no answers, documents or notes."""
    lines = [
        "# Benefit timing sheet (S5-02)",
        "",
        "Answer each question by hand from the documents in data/raw/. Do not open",
        "evals/benefit_set.toml (it holds the answers) until every question is timed.",
        "",
        "For each question:",
        "1. Start a stopwatch when you start reading the question.",
        "2. Find the answer: PDF viewer, Finder, Ctrl+F and machine translation are allowed;",
        "   chat assistants and this project's own tools are not.",
        "3. Stop when you have written the value, the document ID and the page.",
        f"4. After {max_seconds // 60} minutes, stop and record it as not found.",
        "",
        "Record each one in evals/manual_baseline.toml.",
        "",
    ]
    for q in questions:
        lines += [f"## {q.id}", "", q.question, ""]
    return "\n".join(lines)


class ManualAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^B\d{2}$")
    minutes: float = Field(ge=0)  # 0: not timed yet
    found: bool = False
    answer: str = ""  # the value as the person wrote it
    doc_id: str = Field(default="", pattern=r"^(D\d{3})?$")
    page: int = Field(default=0, ge=0)  # 0: no page (HTML) or not found
    tools: str = ""  # e.g. "Ctrl+F, DeepL"
    notes: str = ""

    @property
    def timed(self) -> bool:
        return self.minutes > 0

    @property
    def seconds(self) -> float:
        return self.minutes * 60

    @model_validator(mode="after")
    def found_has_a_source(self) -> "ManualAnswer":
        if self.found and not (self.answer.strip() and self.doc_id):
            raise ValueError(f"{self.id}: found = true needs the answer and the doc_id")
        return self


class ManualSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: str = ""  # YYYY-MM-DD of the timing
    person: str = ""
    setup: str = ""  # machine, PDF viewer, translation tool


class ManualBaseline(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session: ManualSession
    answer: list[ManualAnswer] = Field(min_length=1)

    def by_id(self) -> dict[str, ManualAnswer]:
        return {a.id: a for a in self.answer}


def load_manual(
    path: Path, questions: Sequence[BenefitQuestion], max_seconds: float
) -> ManualBaseline:
    """The person's answers, one row per benefit question; raises ValueError naming every
    problem. A timed row may not exceed max_seconds (the cap of the sheet)."""
    data = read_toml(path)
    try:
        manual = ManualBaseline.model_validate(data)
    except ValidationError as error:
        problems = [f"{data_location(data, e['loc']) or ''}: {e['msg']}" for e in error.errors()]
        raise ValueError(f"{path.name}:\n  " + "\n  ".join(problems)) from error
    ids = [a.id for a in manual.answer]
    wanted = [q.id for q in questions]
    problems = []
    if sorted(ids) != sorted(wanted) or len(set(ids)) != len(ids):
        problems.append(f"rows {ids} must be exactly the questions {wanted}, once each")
    for a in manual.answer:
        if a.seconds > max_seconds:
            problems.append(f"{a.id}: {a.minutes:g} min is over the {max_seconds / 60:g} min cap")
    if problems:
        raise ValueError(f"{path.name}:\n  " + "\n  ".join(problems))
    return manual


def template(questions: Sequence[BenefitQuestion]) -> str:
    """An empty evals/manual_baseline.toml for these questions."""
    lines = [
        "[session]",
        'date = ""      # YYYY-MM-DD',
        'person = ""    # e.g. "the author"',
        'setup = ""     # machine, PDF viewer, translation tool',
        "",
    ]
    for q in questions:
        lines += [
            "[[answer]]",
            f'id = "{q.id}"',
            "minutes = 0   # 0 = not timed yet",
            "found = false",
            'answer = ""',
            'doc_id = ""',
            "page = 0",
            'tools = ""',
            'notes = ""',
            "",
        ]
    return "\n".join(lines)

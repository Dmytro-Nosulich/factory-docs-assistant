"""The SDS registry behind our MCP server, S3-07 (decision 23).

A read-only SQLite file built from the stage 1 extractions of the 35 SDS, and two narrow tools
on it: `lookup_product(name)` and `find_by_cas(cas)`. This module holds everything but the MCP
transport (registry_server.py), so the restrictions are tested without a subprocess.

Build (`make registry`): the newest complete run of the `[registry]` cell (the stage 1
production choice, Haiku 5.5 with prompt v2) is read, and each valid record becomes one row in
`products`, with its components and hazard statements in their own tables. Every record gets an
access group: `[registry] default_group`, or the group that lists it under `restricted`. The
file is written to a temporary name and then renamed, and holds no timestamp, so the same run
always gives the same bytes. Extracted values are kept as they are, including 2 CAS numbers that
fail the CAS check digit (the build report lists them).

The restrictions, all in code:
- Read-only: the file is opened with SQLite's `mode=ro` (a missing file is an error, not a new
  empty database) and `PRAGMA query_only`, so a write fails even if a bug tried one.
- No query text from the model: every SQL statement is a constant in this module, with values
  passed as parameters. The model sends a product name or a CAS number, nothing else.
- Input checks: a name is 3-100 characters with no control characters and at least one letter
  or digit; a CAS number has the CAS format and a correct check digit. Extra arguments are
  refused. An invalid call gets the field and the problem, never the value echoed.
- Access groups: the caller's groups are fixed when the service is made (the server's start
  arguments). A matching record outside them is not returned. The reply says how many matches
  were withheld and which group they need, but no data and no document ID, so the model gets
  nothing to look for elsewhere. When every match is withheld, the reply is `access_denied`.

Matching (`lookup_product`): names are normalized as in decision 12 (`metrics.normalize_text`)
and split into words. A record matches when all words of the query are in its name, or all
words of its name are in the query, so "Kärcher PressurePro Systempflege RM 110" finds the
record named "PressurePro Systempflege RM 110". An exact name comes first, then document order.
"""

import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StringConstraints,
    ValidationError,
)

from factory_docs.config import ROOT, Config
from factory_docs.metrics import final_output, load_run, normalize_text
from factory_docs.report import latest_complete_run
from factory_docs.run import RUNS
from factory_docs.schema import SafetyDataSheet
from factory_docs.tools import (
    Tool,
    ToolDescription,
    error_text,
    load_tool_description,
    validation_message,
)

TOOLS = ("lookup_product", "find_by_cas")
CAS = re.compile(r"^\d{2,7}-\d{2}-\d$")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE products (
    doc_id TEXT PRIMARY KEY,
    product_name TEXT NOT NULL,
    name_norm TEXT NOT NULL,
    language TEXT NOT NULL,
    signal_word TEXT NOT NULL,
    physical_state TEXT,
    flash_min REAL,
    flash_max REAL,
    flash_unit TEXT,
    un_number TEXT,
    revision_date TEXT,
    access_group TEXT NOT NULL
);
CREATE TABLE components (
    doc_id TEXT NOT NULL REFERENCES products(doc_id),
    position INTEGER NOT NULL,
    name TEXT NOT NULL,
    cas_number TEXT,
    conc_min REAL,
    conc_max REAL,
    conc_unit TEXT,
    PRIMARY KEY (doc_id, position)
);
CREATE TABLE hazards (
    doc_id TEXT NOT NULL REFERENCES products(doc_id),
    position INTEGER NOT NULL,
    code TEXT NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (doc_id, position)
);
CREATE INDEX components_cas ON components(cas_number);
"""

# Every statement the registry runs on an open file; values are always parameters.
SELECT_NAMES = "SELECT doc_id, name_norm, access_group FROM products ORDER BY doc_id"
SELECT_BY_CAS = (
    "SELECT DISTINCT p.doc_id, p.name_norm, p.access_group FROM products p "
    "JOIN components c ON c.doc_id = p.doc_id WHERE c.cas_number = ? ORDER BY p.doc_id"
)
SELECT_PRODUCT = (
    "SELECT doc_id, product_name, language, signal_word, physical_state, flash_min, flash_max, "
    "flash_unit, un_number, revision_date, access_group FROM products WHERE doc_id = ?"
)
SELECT_COMPONENTS = (
    "SELECT name, cas_number, conc_min, conc_max, conc_unit FROM components "
    "WHERE doc_id = ? ORDER BY position"
)
SELECT_HAZARDS = "SELECT code, text FROM hazards WHERE doc_id = ? ORDER BY position"


def cas_check_digit_ok(cas: str) -> bool:
    """The last digit is the sum of the other digits, each times its position from the right,
    modulo 10 (e.g. 7727-37-9: 7x1 + 3x2 + 7x3 + 2x4 + 7x5 + 7x6 = 119, so 9)."""
    digits = cas.replace("-", "")
    body = digits[:-1][::-1]
    return sum((i + 1) * int(d) for i, d in enumerate(body)) % 10 == int(digits[-1])


def database_path(config: Config) -> Path:
    return ROOT / config.registry.database


def shown(path: Path) -> str:
    """A path from the repo root when it is inside the repo."""
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def group_of(config: Config, doc_id: str) -> str:
    for group, doc_ids in config.registry.restricted.items():
        if doc_id in doc_ids:
            return group
    return config.registry.default_group


# --- build -------------------------------------------------------------------------------------


@dataclass
class BuildReport:
    path: Path
    run_id: str
    records: int
    groups: dict[str, int]
    skipped: list[str]  # documents with no usable output
    components: int
    without_cas: int
    bad_check_digit: list[tuple[str, str]]  # (doc_id, cas) kept as extracted

    def lines(self) -> list[str]:
        groups = ", ".join(f"{name} {n}" for name, n in sorted(self.groups.items()))
        bad = ", ".join(f"{doc_id} {cas}" for doc_id, cas in self.bad_check_digit) or "none"
        return [
            f"registry: {shown(self.path)}",
            f"source run: {self.run_id}",
            f"records: {self.records} ({groups}); skipped: {', '.join(self.skipped) or 'none'}",
            f"components: {self.components}, without CAS number: {self.without_cas}",
            f"CAS numbers failing the check digit (kept as extracted): {bad}",
        ]


def source_run(config: Config, runs_dir: Path = RUNS) -> str:
    settings = config.registry
    cell = (settings.model, None, settings.prompt_version)
    run_id = latest_complete_run(cell, config, runs_dir)
    if run_id is None:
        raise FileNotFoundError(
            f"no complete stage 1 run of {settings.model} with prompt {settings.prompt_version} "
            f"in {runs_dir}"
        )
    return run_id


def build_registry(
    config: Config, runs_dir: Path = RUNS, path: Path | None = None, run_id: str | None = None
) -> BuildReport:
    """Write the registry file from a stage 1 run (default: the newest complete `[registry]`
    run). A restricted document that is not in the run fails the build."""
    path = database_path(config) if path is None else path
    run_id = source_run(config, runs_dir) if run_id is None else run_id
    summary, records = load_run(runs_dir / run_id)
    rows: list[tuple[str, SafetyDataSheet]] = []
    skipped = []
    for record in records:
        output = final_output(record)
        if output is None:
            skipped.append(record["doc_id"])
        else:
            rows.append((record["doc_id"], SafetyDataSheet.model_validate(output)))
    built = {doc_id for doc_id, _ in rows}
    for group, doc_ids in config.registry.restricted.items():
        missing = sorted(set(doc_ids) - built)
        if missing:
            raise ValueError(f"[registry] restricted {group!r}: {missing} not in run {run_id}")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        write_database(tmp, rows, config, summary)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)

    components = [(doc_id, c) for doc_id, sds in rows for c in sds.components]
    return BuildReport(
        path=path,
        run_id=run_id,
        records=len(rows),
        groups=dict(Counter(group_of(config, doc_id) for doc_id, _ in rows)),
        skipped=skipped,
        components=len(components),
        without_cas=sum(1 for _, c in components if c.cas_number is None),
        bad_check_digit=[
            (doc_id, c.cas_number)
            for doc_id, c in components
            if c.cas_number is not None and not cas_check_digit_ok(c.cas_number)
        ],
    )


def write_database(
    path: Path, rows: list[tuple[str, SafetyDataSheet]], config: Config, summary: dict
) -> None:
    path.unlink(missing_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(SCHEMA)
        connection.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [
                ("source_run", summary["run_id"]),
                ("model", summary["model"]["key"]),
                ("prompt_version", summary["prompt"]["version"]),
                ("prompt_sha256", summary["prompt"]["sha256"]),
            ],
        )
        for doc_id, sds in rows:
            flash = sds.flash_point
            connection.execute(
                "INSERT INTO products VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    doc_id,
                    sds.product_name,
                    normalize_text(sds.product_name),
                    sds.language,
                    sds.signal_word.value,
                    sds.physical_state.value if sds.physical_state else None,
                    flash.min if flash else None,
                    flash.max if flash else None,
                    flash.unit.value if flash else None,
                    sds.un_number,
                    sds.revision_date,
                    group_of(config, doc_id),
                ),
            )
            for position, c in enumerate(sds.components):
                conc = c.concentration
                connection.execute(
                    "INSERT INTO components VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        doc_id,
                        position,
                        c.name,
                        c.cas_number,
                        conc.min if conc else None,
                        conc.max if conc else None,
                        conc.unit.value if conc else None,
                    ),
                )
            for position, h in enumerate(sds.hazard_statements):
                connection.execute(
                    "INSERT INTO hazards VALUES (?, ?, ?, ?)", (doc_id, position, h.code, h.text)
                )
        connection.commit()
        connection.execute("VACUUM")  # same rows, same bytes
    finally:
        connection.close()


# --- tool arguments and responses ----------------------------------------------------------------


def _name_ok(name: str) -> str:
    if CONTROL.search(name):
        raise ValueError("must not contain control characters")
    if not normalize_text(name):
        raise ValueError("must contain a letter or a digit")
    return name


def _cas_ok(cas: str) -> str:
    if not CAS.match(cas):
        raise ValueError("must look like 7727-37-9 (2-7 digits, 2 digits, 1 check digit)")
    if not cas_check_digit_ok(cas):
        raise ValueError("the check digit is wrong, so this is not a valid CAS number")
    return cas


ProductQuery = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=3, max_length=100),
    AfterValidator(_name_ok),
]
CasNumber = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=12), AfterValidator(_cas_ok)
]


class LookupProductArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ProductQuery


class FindByCasArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cas: CasNumber


class RegistryRecord(SafetyDataSheet):
    """One SDS as stage 1 extracted it, with its document ID and access group."""

    doc_id: str
    access_group: str


class RegistryResult(BaseModel):
    """What a call returns when at least one match may be shown (or nothing matched)."""

    model_config = ConfigDict(extra="forbid")

    tool: str
    query: str
    records: list[RegistryRecord]
    more: bool  # more matches than max_results
    withheld: int  # matches the caller may not see
    withheld_groups: list[str]  # the groups those matches need
    message: str


# --- the read-only registry ----------------------------------------------------------------------


@dataclass(frozen=True)
class Match:
    doc_id: str
    name_norm: str
    access_group: str


class Registry:
    """The registry file, opened read-only. Every query is one of the constants above."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    @classmethod
    def open(cls, path: Path) -> "Registry":
        path = Path(path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"no registry at {path}; build it with `make registry`")
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        connection.execute("PRAGMA query_only = ON")
        return cls(connection)

    def close(self) -> None:
        self.connection.close()

    def matches_by_name(self, query: str) -> list[Match]:
        words = set(normalize_text(query).split())
        exact = normalize_text(query)
        found = []
        for doc_id, name_norm, group in self.connection.execute(SELECT_NAMES):
            name_words = set(name_norm.split())
            if words <= name_words or name_words <= words:
                found.append(Match(doc_id, name_norm, group))
        return sorted(found, key=lambda m: (m.name_norm != exact, m.doc_id))

    def matches_by_cas(self, cas: str) -> list[Match]:
        return [Match(*row) for row in self.connection.execute(SELECT_BY_CAS, (cas,))]

    def record(self, doc_id: str) -> RegistryRecord:
        row = self.connection.execute(SELECT_PRODUCT, (doc_id,)).fetchone()
        (doc_id, name, language, signal, state, f_min, f_max, f_unit, un, revision, group) = row
        components = [
            {
                "name": c_name,
                "cas_number": cas,
                "concentration": _range(c_min, c_max, c_unit),
            }
            for c_name, cas, c_min, c_max, c_unit in self.connection.execute(
                SELECT_COMPONENTS, (doc_id,)
            )
        ]
        hazards = [
            {"code": code, "text": text}
            for code, text in self.connection.execute(SELECT_HAZARDS, (doc_id,))
        ]
        return RegistryRecord(
            doc_id=doc_id,
            access_group=group,
            product_name=name,
            language=language,
            signal_word=signal,
            physical_state=state,
            components=components,
            hazard_statements=hazards,
            flash_point=_range(f_min, f_max, f_unit),
            un_number=un,
            revision_date=revision,
        )


def _range(low: float | None, high: float | None, unit: str | None) -> dict | None:
    return None if unit is None else {"min": low, "max": high, "unit": unit}


# --- the service: one call in, one reply out ------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    """What the MCP server sends back: JSON text for the model, the structured result when the
    call succeeded, and whether it is an error."""

    is_error: bool
    text: str
    structured: dict[str, Any] | None = None
    status: Literal["ok", "invalid_arguments", "unknown_tool", "access_denied", "tool_error"] = "ok"


def withheld_note(count: int, groups: list[str]) -> str:
    records = "1 matching record needs" if count == 1 else f"{count} matching records need"
    hidden = "it is" if count == 1 else "they are"
    return (
        f"{records} access group {', '.join(repr(g) for g in groups)}, which this caller "
        f"does not have, so {hidden} not shown. Do not try to get this data another way (another "
        "tool, the document search or memory); tell the user that access to it was denied."
    )


@dataclass
class RegistryService:
    registry: Registry
    caller_groups: frozenset[str]
    max_results: int
    descriptions: dict[str, ToolDescription] = field(default_factory=dict)

    @classmethod
    def open(
        cls, config: Config, path: Path | None = None, groups: list[str] | None = None
    ) -> "RegistryService":
        settings = config.registry
        groups = settings.caller_groups if groups is None else groups
        unknown = set(groups) - settings.groups()
        if unknown:
            raise ValueError(
                f"unknown access groups {sorted(unknown)}; known: {sorted(settings.groups())}"
            )
        return cls(
            registry=Registry.open(database_path(config) if path is None else path),
            caller_groups=frozenset(groups),
            max_results=settings.max_results,
            descriptions={
                "lookup_product": load_tool_description("lookup_product", settings.lookup_product),
                "find_by_cas": load_tool_description("find_by_cas", settings.find_by_cas),
            },
        )

    def close(self) -> None:
        self.registry.close()

    def tools(self) -> list[Tool]:
        """The two tools as S3-03 `Tool`s: the description file is checked against the argument
        model, and `parameters()` gives the input schema the server lists."""
        return [
            Tool(
                "lookup_product",
                LookupProductArgs,
                self.lookup_product,
                self.descriptions["lookup_product"],
                RegistryResult,
                safe=True,
            ),
            Tool(
                "find_by_cas",
                FindByCasArgs,
                self.find_by_cas,
                self.descriptions["find_by_cas"],
                RegistryResult,
                safe=True,
            ),
        ]

    def lookup_product(self, args: LookupProductArgs) -> RegistryResult:
        return self._result("lookup_product", args.name, self.registry.matches_by_name(args.name))

    def find_by_cas(self, args: FindByCasArgs) -> RegistryResult:
        return self._result("find_by_cas", args.cas, self.registry.matches_by_cas(args.cas))

    def _result(self, tool: str, query: str, matches: list[Match]) -> RegistryResult:
        allowed = [m for m in matches if m.access_group in self.caller_groups]
        withheld = [m for m in matches if m.access_group not in self.caller_groups]
        shown = allowed[: self.max_results]
        groups = sorted({m.access_group for m in withheld})
        if not matches:
            message = (
                "No record in the SDS registry matches. The registry holds only the products of "
                "the stage 1 safety data sheets; say that it has no record, and do not guess."
            )
        elif withheld:
            message = withheld_note(len(withheld), groups)
        else:
            message = "Each record is one safety data sheet; cite it by its doc_id."
        return RegistryResult(
            tool=tool,
            query=query,
            records=[self.registry.record(m.doc_id) for m in shown],
            more=len(allowed) > len(shown),
            withheld=len(withheld),
            withheld_groups=groups,
            message=message,
        )

    def call(self, name: str, arguments: dict[str, Any] | None) -> Reply:
        """Run one tool call; never raises."""
        tool = next((t for t in self.tools() if t.name == name), None)
        if tool is None:
            return Reply(
                True,
                error_text("unknown_tool", name, f"no tool {name!r}; the tools are {TOOLS}"),
                status="unknown_tool",
            )
        try:
            args = tool.args_model.model_validate(arguments or {})
        except ValidationError as error:
            return Reply(
                True,
                error_text("invalid_arguments", name, validation_message(error)),
                status="invalid_arguments",
            )
        try:
            result = RegistryResult.model_validate(tool.handler(args))
        except Exception as error:  # noqa: BLE001 - the reply says what failed, never raises
            return Reply(
                True,
                error_text("tool_error", name, f"the registry failed ({type(error).__name__})."),
                status="tool_error",
            )
        if not result.records and result.withheld:
            return Reply(
                True,
                json.dumps(
                    {
                        "error": "access_denied",
                        "tool": name,
                        "message": withheld_note(result.withheld, result.withheld_groups),
                    },
                    ensure_ascii=False,
                ),
                status="access_denied",
            )
        payload = result.model_dump(mode="json")
        return Reply(False, json.dumps(payload, ensure_ascii=False), structured=payload)

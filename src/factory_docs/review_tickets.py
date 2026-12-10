"""The side-effect tool, S3-06 (decision 24): `create_review_ticket` asks the safety team to
review a product by appending a ticket to a local JSONL outbox (`[tools] outbox`, gitignored).

The order of the checks, all in code (the prompt cannot skip any of them):
1. A missing product name or reason raises `NeedsInput`: the model is told to ask the user,
   and nothing is confirmed or written. Both arguments may be null in the schema, so a model
   that does not know a value can say so instead of inventing one (user's choice, 2026-11-29).
   A value the model guesses anyway is shown to the person at step 3.
2. The idempotency key is looked up in the outbox. A ticket with that key is returned as
   `already_exists`: no second confirmation and no second write.
3. The confirm policy is asked, once per key in a request: a decline stays a decline, so the
   model cannot ask the person again and again. The arguments model forbids extra fields, so
   there is no argument such as `confirmed` that could replace this step.
4. Only on yes is the ticket appended (flushed and synced), and `created` is returned.

Idempotency key (user's choice, 2026-11-29): sha256 of the request ID and the normalized product
name (`metrics.normalize_text`, decision 12). The reason is left out, because the model rewords
it when it calls a tool again. The request ID is `--request-id` when given, else a hash of the
question text, so the model calling twice, a retry after a lost connection (`FAULTS=lost`; the
registry retries this tool because the key makes that safe) and the same question sent again
all end with one ticket. A different question about the same product gets its own ticket.

The policies: `ask` prints the ticket and reads y/N from the terminal (anything but y or yes,
and no terminal at all, means no), `yes` and `no` are for evals and tests.

Known limits: the outbox is a local file for one process at a time (no lock); and the time a
person takes to answer counts against the request timeout (tools.py).

The service (S4-07, decision 39) has no terminal: `service.actions.DeferredTickets` runs steps 1
and 2 the same way, then stores a pending action in Redis and returns `pending_confirmation`; a
confirm endpoint writes the ticket later. That outcome never comes from this module.
"""

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from factory_docs.config import ROOT, Config
from factory_docs.metrics import normalize_text
from factory_docs.tools import NeedsInput, Tool, load_tool_description

TOOL = "create_review_ticket"
REQUIRED = ("product_name", "reason")
CHUNK_ID = r"^D\d{3}-s-\d{4}$"  # a structure chunk ID, as in corpus_tools

Outcome = Literal["created", "already_exists", "declined", "pending_confirmation"]
Priority = Literal["low", "normal", "high"]
ProductName = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]


class CreateReviewTicketArgs(BaseModel):
    """product_name and reason may be null or blank: code turns that into `needs_input`."""

    model_config = ConfigDict(extra="forbid")

    product_name: ProductName | None = None
    reason: Reason | None = None
    priority: Priority = "normal"
    chunk_ids: list[Annotated[str, Field(pattern=CHUNK_ID)]] = Field(
        default_factory=list, max_length=10
    )


class TicketResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Outcome
    ticket_id: str | None  # None: declined or pending, no ticket exists
    idempotency_key: str
    product_name: str
    priority: Priority
    message: str


@dataclass(frozen=True)
class TicketPreview:
    """What the person sees before saying yes or no."""

    ticket_id: str
    idempotency_key: str
    product_name: str
    reason: str
    priority: str
    chunk_ids: list[str]
    outbox: str

    def describe(self) -> str:
        lines = [
            "The agent wants to create a review ticket:",
            f"  ticket:   {self.ticket_id}",
            f"  product:  {self.product_name}",
            f"  reason:   {self.reason}",
            f"  priority: {self.priority}",
            f"  sources:  {', '.join(self.chunk_ids) or 'none'}",
            f"  outbox:   {self.outbox}",
        ]
        return "\n".join(lines)


class ConfirmPolicy(Protocol):
    name: str

    def __call__(self, preview: TicketPreview) -> bool: ...


class AlwaysYes:
    name = "yes"

    def __call__(self, preview: TicketPreview) -> bool:
        return True


class AlwaysNo:
    name = "no"

    def __call__(self, preview: TicketPreview) -> bool:
        return False


class AskInTerminal:
    """Shows the ticket and reads the answer; only y or yes is a yes."""

    name = "ask"

    def __init__(
        self,
        read: Callable[[str], str] = input,
        write: Callable[[str], None] = print,
    ):
        self.read = read
        self.write = write

    def __call__(self, preview: TicketPreview) -> bool:
        self.write(preview.describe())
        try:
            reply = self.read("Create this ticket? [y/N] ")
        except EOFError:  # no terminal (CI, a pipe that ended): never a yes
            self.write("No answer, so the ticket is not created.")
            return False
        return reply.strip().casefold() in {"y", "yes"}


POLICIES: dict[str, Callable[[], ConfirmPolicy]] = {
    "ask": AskInTerminal,
    "yes": AlwaysYes,
    "no": AlwaysNo,
}


def confirm_policy(name: str) -> ConfirmPolicy:
    if name not in POLICIES:
        raise ValueError(
            f"unknown confirm policy {name!r}; the policies are: {', '.join(POLICIES)}"
        )
    return POLICIES[name]()


def request_id_for(question: str) -> str:
    """The default request ID: the same question gives the same ID."""
    return hashlib.sha256(question.strip().encode("utf-8")).hexdigest()[:16]


def idempotency_key(request_id: str, product_name: str) -> str:
    text = json.dumps([request_id, normalize_text(product_name)], ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ticket_id(key: str) -> str:
    return f"RT-{key[:10]}"


class Outbox:
    """One JSON ticket per line, append only."""

    def __init__(self, path: Path):
        self.path = path

    def tickets(self) -> list[dict]:
        if not self.path.exists():
            return []
        tickets = []
        for n, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                tickets.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise ValueError(f"{self.path.name} line {n} is not JSON: {e.msg}") from e
        return tickets

    def find(self, key: str) -> dict | None:
        return next((t for t in self.tickets() if t.get("idempotency_key") == key), None)

    def append(self, ticket: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(ticket, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())


def shown(path: Path) -> str:
    """The outbox path as the person and the trace see it: from the repo root when inside it."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


@dataclass
class ReviewTickets:
    """The handler for one agent request; `actions` is what really happened, for the trace."""

    outbox: Outbox
    confirm: ConfirmPolicy
    request_id: str
    question: str
    decisions: dict[str, bool] = field(default_factory=dict)  # key -> the person's answer
    actions: list[dict] = field(default_factory=list)

    def header(self) -> dict:
        """What the trace says about the ticket tool."""
        return {
            "request_id": self.request_id,
            "confirm_policy": self.confirm.name,
            "outbox": shown(self.outbox.path),
        }

    def key_for(self, args: CreateReviewTicketArgs) -> str:
        """Step 1 and the idempotency key: NeedsInput when the product or the reason is
        missing (and the trace says so)."""
        missing = [name for name in REQUIRED if not getattr(args, name)]
        if missing:
            self.actions.append({"action": "needs_input", "fields": missing})
            raise NeedsInput(missing)
        return idempotency_key(self.request_id, args.product_name)

    def preview(self, args: CreateReviewTicketArgs, key: str) -> TicketPreview:
        return TicketPreview(
            ticket_id(key),
            key,
            args.product_name,
            args.reason,
            args.priority,
            list(args.chunk_ids),
            shown(self.outbox.path),
        )

    @staticmethod
    def result(
        args: CreateReviewTicketArgs, key: str, outcome: Outcome, ticket: str | None, message: str
    ) -> TicketResult:
        return TicketResult(
            outcome=outcome,
            ticket_id=ticket,
            idempotency_key=key,
            product_name=args.product_name,
            priority=args.priority,
            message=message,
        )

    def create(self, args: CreateReviewTicketArgs) -> TicketResult:
        key = self.key_for(args)
        tid = ticket_id(key)

        def result(outcome: Outcome, ticket: str | None, message: str) -> TicketResult:
            return self.result(args, key, outcome, ticket, message)

        existing = self.outbox.find(key)
        if existing is not None:
            self.actions.append({"action": "already_exists", "ticket_id": existing["ticket_id"]})
            return result(
                "already_exists",
                existing["ticket_id"],
                already_exists_message(existing["created_at"]),
            )

        approved = self.decisions.get(key)
        asked = approved is None
        if asked:
            approved = bool(self.confirm(self.preview(args, key)))
            self.decisions[key] = approved
        if not approved:
            self.actions.append({"action": "declined", "ticket_id": tid, "asked": asked})
            return result(
                "declined",
                None,
                "The person did not confirm this ticket, so it was not created. Do not call "
                f"{TOOL} again for it in this request, and do not say that a ticket was created.",
            )

        record = ticket_record(
            self.preview(args, key), self.request_id, self.question, self.confirm.name
        )
        self.outbox.append(record)
        self.actions.append({"action": "created", "ticket_id": tid})
        return result("created", tid, f"Ticket {tid} was created. Tell the user its ticket_id.")


def already_exists_message(created_at: str) -> str:
    return (
        f"A ticket for this product was already created for this request (at {created_at}). "
        "Nothing new was written. Tell the user its ticket_id."
    )


def ticket_record(
    preview: TicketPreview, request_id: str, question: str, confirmed_by: str
) -> dict:
    """One outbox line (the service adds its action ID, S4-07)."""
    return {
        "ticket_id": preview.ticket_id,
        "idempotency_key": preview.idempotency_key,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "request_id": request_id,
        "question": question,
        "product_name": preview.product_name,
        "reason": preview.reason,
        "priority": preview.priority,
        "chunk_ids": list(preview.chunk_ids),
        "confirmed_by": confirmed_by,
    }


def review_tickets_for(
    config: Config,
    confirm: ConfirmPolicy,
    question: str,
    request_id: str | None = None,
    outbox: Path | None = None,
) -> ReviewTickets:
    """The handler with the `[tools] outbox` (or another path) and the default request ID."""
    return ReviewTickets(
        outbox=Outbox(outbox or ROOT / config.tools.outbox),
        confirm=confirm,
        request_id=request_id or request_id_for(question),
        question=question,
    )


def review_ticket_tool(config: Config, tickets: ReviewTickets) -> Tool:
    """A side-effect tool that is safe to retry, because of its idempotency key."""
    return Tool(
        TOOL,
        CreateReviewTicketArgs,
        tickets.create,
        load_tool_description(TOOL, config.tools.create_review_ticket),
        TicketResult,
        safe=True,
        side_effect=True,
    )

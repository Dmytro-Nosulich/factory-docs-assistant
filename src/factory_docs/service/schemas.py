"""Request and response bodies of the service (S4-05), as Pydantic models; the stream's `done`
and `error` data (S4-06) reuse them.

An unknown field in a request is an error (422), not silently ignored, as in config.toml. The
question is stripped first, so a blank question is empty and refused. Its maximum length is
`[api] max_question_chars`, checked by the route (the model cannot read config); so are the
request's limits, which may lower the `[agent]` limits but never raise them (S4-07).
"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from factory_docs.agent import CitationStatus, StopReason
from factory_docs.memory import SESSION_NAME

TRACE_ID = r"^[0-9a-f]{32}$"
# input_blocked (S4-13): the input check refused the request before the agent ran.
ServiceStopReason = StopReason | Literal["input_blocked"]


class LimitsIn(BaseModel):
    """The stage 3 limits for one request (S4-07). Each one may only be lower than the server's
    `[agent]` value (above it: 422); a missing one is the server's value."""

    model_config = ConfigDict(extra="forbid")

    max_steps: int | None = Field(
        None, ge=2, description="Model calls, the wrap-up included (at least 2)."
    )
    max_tokens: int | None = Field(None, gt=0, description="Tokens over all model calls.")
    max_usd: float | None = Field(None, gt=0, description="Cost over all model calls, in USD.")
    request_timeout_s: float | None = Field(None, gt=0, description="Seconds for the request.")


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, description="The question for the agent.")
    session_id: str | None = Field(
        None,
        pattern=SESSION_NAME.pattern,
        description=(
            "A dialog: earlier turns of this session (of this API key) go to the model, and "
            "the answer becomes its next turn. Letters, digits, - and _, up to 64."
        ),
    )
    limits: LimitsIn | None = None


class Guardrails(BaseModel):
    """The checks on this request (S4-06, S4-12, S4-13; service.output_checks). citations: the
    citation status. flag: the line code added under the answer when its citations failed,
    else null. blocked: the answer is a refusal from code, not the model's: the input check
    refused the question (input_rules names the rules), or an output check withheld the answer
    (output_reasons: canary, data_marker or action_without_confirm). pii_masked (S4-12): how
    many distinct personal data values of each kind were masked in this request's text before
    anything else saw it (factory_docs.pii), e.g. {"phone": 1}; empty when none.
    documents_flagged (S4-13): chunks and records whose text looks like an instruction to an AI
    (`suspicious_instruction`); they are flagged, not removed."""

    citations: CitationStatus
    flag: str | None
    blocked: bool
    pii_masked: dict[str, int] = Field(default_factory=dict)
    input_rules: list[str] = Field(default_factory=list)
    documents_flagged: list[str] = Field(default_factory=list)
    output_reasons: list[str] = Field(default_factory=list)


class PendingAction(BaseModel):
    """A review ticket that waits for the user (S4-07, decision 39): confirm it with
    `POST /v1/actions/{action_id}/confirm`, or drop it with `/reject`, before expires_at.
    warnings (S4-13): set when the request read a flagged document, so check that the ticket is
    something you asked for before you confirm it."""

    action_id: str
    ticket_id: str
    product_name: str
    reason: str
    priority: str
    chunk_ids: list[str]
    expires_at: str
    warnings: list[str] = Field(default_factory=list)


class AskResponse(BaseModel):
    """One answer of the agent. partial: a limit stopped it (stop_reason names which one), and
    the answer says what it did not check. citations: the citation check (S3-09): none, ok,
    repaired, failed (the answer ends with a line naming the unverified citations) or not_checked
    (a partial result built by code). guardrails: the checks (S4-06, S4-13). S4-07: session_id
    and turn (the turn's number in the session; null without a session), and the actions that
    wait for the user's confirmation. stop_reason input_blocked (S4-13): the input check refused
    the question, and no model was called. S4-15 (decision 40): fallback, the primary model
    failed and the fallback model wrote the answer (or its later part); degraded, both models
    failed and this is an earlier stored answer to the same question, with `notice` saying so
    and when it was stored. The same body is the data of the stream's `done` event."""

    trace_id: str
    answer: str
    stop_reason: ServiceStopReason
    partial: bool
    citations: CitationStatus
    guardrails: Guardrails
    model_calls: int
    tokens: int
    cost_usd: float
    elapsed_s: float
    session_id: str | None = None
    turn: int | None = None
    pending_actions: list[PendingAction] = Field(default_factory=list)
    fallback: bool = False
    degraded: bool = False
    notice: str | None = None


class FeedbackRequest(BaseModel):
    """A rating of one earlier answer (S4-07, the API form of `make feedback`): the newest turn
    of a session (or turn `turn`), or the request with this trace_id. A down rating may carry a
    correction in the user's words."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    session_id: str | None = Field(None, pattern=SESSION_NAME.pattern)
    turn: int | None = Field(None, ge=1)
    trace_id: str | None = Field(None, pattern=TRACE_ID)
    rating: Literal["up", "down"]
    correction: str | None = None

    @model_validator(mode="after")
    def one_target(self) -> Self:
        if (self.session_id is None) == (self.trace_id is None):
            raise ValueError("give exactly one of session_id and trace_id")
        if self.turn is not None and self.session_id is None:
            raise ValueError("turn goes with session_id")
        return self


class FeedbackStored(BaseModel):
    action: Literal["stored", "replaced"]
    key: str
    expires_at: str
    previous_value: str | None


class FeedbackResponse(BaseModel):
    """What was recorded: every rating is logged; a down rating is also stored as a correction
    in this API key's long-term memory (stored), which the agent sees in later requests."""

    rating: Literal["up", "down"]
    session_id: str | None
    turn: int | None
    trace_id: str | None
    stored: FeedbackStored | None


class ActionResponse(BaseModel):
    """A review ticket action (S4-07). status: pending (waits for the user), created (confirmed;
    the ticket is in the outbox) or rejected. outcome: what this call did (confirm: created or
    already_exists; reject: rejected; null for GET). expires_at: null once confirmed."""

    action_id: str
    status: Literal["pending", "created", "rejected"]
    outcome: Literal["created", "already_exists", "rejected"] | None = None
    ticket_id: str
    product_name: str
    reason: str
    priority: str
    chunk_ids: list[str]
    created_at: str
    expires_at: str | None
    decided_at: str | None = None


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: list | None = None


class ErrorBody(BaseModel):
    error: ErrorDetail
    trace_id: str | None


class StreamError(ErrorBody):
    """The data of the stream's `error` event (S4-06): the error envelope, plus the seconds to
    wait before a retry (the `Retry-After` the JSON route would send), or null."""

    retry_after_s: int | None = None


class JobRequest(BaseModel):
    """A background job (S4-10): questions answered one by one by a worker, each as `/v1/ask`
    would answer it without a session (the answer cache included). At most `[jobs]
    max_questions`; a job of N questions takes N of the key's requests per minute when it is
    submitted. limits: as for `/v1/ask`, applied to every question."""

    model_config = ConfigDict(extra="forbid")

    questions: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]] = Field(
        min_length=1, description="The questions for the agent, answered in this order."
    )
    limits: LimitsIn | None = None


JobStatus = Literal["queued", "running", "done", "failed"]


class JobAccepted(BaseModel):
    """The reply to a submitted job (202): follow status_url (also the Location header)."""

    job_id: str
    status: JobStatus
    total: int
    status_url: str


class JobResult(BaseModel):
    """One question of a job: its answer (the `/v1/ask` body) or the error `/v1/ask` would have
    given. trace_id: the question's own trace (rate it with `/v1/feedback`, or quote it)."""

    index: int
    question: str
    trace_id: str
    status: Literal["answered", "error"]
    answer: AskResponse | None = None
    error: ErrorDetail | None = None


class JobResponse(BaseModel):
    """A job's state (S4-10). status: queued (waits for a worker; also after a worker stopped
    and the job was put back), running, done (every question has a result: an answer or an
    error) or failed (stopped early: error says why, e.g. the key's daily budget ran out or its
    worker stopped twice). progress: done/total. attempts: how many workers started it.
    cost_usd: the sum over the answers so far."""

    job_id: str
    status: JobStatus
    progress: str
    done: int
    total: int
    attempts: int
    cost_usd: float
    created_at: str
    started_at: str | None
    finished_at: str | None
    error: ErrorDetail | None
    results: list[JobResult]


class Health(BaseModel):
    status: Literal["ok", "not_ready"]
    checks: dict[str, bool] = Field(default_factory=dict)

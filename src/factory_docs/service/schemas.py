"""Request and response bodies of the service (S4-05), as Pydantic models; the stream's `done`
and `error` data (S4-06) reuse them.

An unknown field in a request is an error (422), not silently ignored, as in config.toml. The
question is stripped first, so a blank question is empty and refused. Its maximum length is
`[api] max_question_chars`, checked by the route (the model cannot read config).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from factory_docs.agent import CitationStatus, StopReason


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, description="The question for the agent.")


class Guardrails(BaseModel):
    """The output checks on the final, checked answer (S4-06; service.output_checks). citations:
    the citation status. flag: the line code added under the answer when its citations failed,
    else null. blocked: the answer was withheld (always false until S4-13 adds checks that
    block)."""

    citations: CitationStatus
    flag: str | None
    blocked: bool


class AskResponse(BaseModel):
    """One answer of the agent. partial: a limit stopped it (stop_reason names which one), and
    the answer says what it did not check. citations: the citation check (S3-09): none, ok,
    repaired, failed (the answer ends with a line naming the unverified citations) or not_checked
    (a partial result built by code). guardrails: the output checks (S4-06). The same body is
    the data of the stream's `done` event."""

    trace_id: str
    answer: str
    stop_reason: StopReason
    partial: bool
    citations: CitationStatus
    guardrails: Guardrails
    model_calls: int
    tokens: int
    cost_usd: float
    elapsed_s: float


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


class Health(BaseModel):
    status: Literal["ok", "not_ready"]
    checks: dict[str, bool] = Field(default_factory=dict)

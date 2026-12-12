"""The agent loop with limits and a trace, S3-04 (decision 21: our own loop, no framework).

One request: the system prompt and the question go to the model with the registry's tools. While
the model asks for tools, the registry runs them (every failure comes back as text, S3-03) and
the results go back to the model. The loop ends when the model answers in text, or when a limit
stops it.

Limits per request (`[agent]` in config.toml):
- max_steps: model calls, the wrap-up call included;
- max_tokens: prompt + completion tokens over all calls (what the request costs);
- max_usd: reported cost over all calls;
- request_timeout_s: wall-clock seconds; a tool call never waits longer than the time left.

Before every tool step the loop estimates the next call: the last call's reported prompt +
completion tokens (the history so far), plus the new messages at CHARS_PER_TOKEN characters per
token, plus OUTPUT_RESERVE tokens for the reply. A tool step runs only while that call *and* a
wrap-up call of about the same size still fit (`used + 2 x next <= limit`), so a limit stops the
loop with room left for an answer. Then one wrap-up call with tools off (`tool_choice="none"`)
asks the model for a partial answer from what it has found. If even that call would not fit the
hard limits, or the time is up, or the model service fails, the partial result is built by code
instead: the stop reason, the tools that ran and the chunks seen (user's choice, 2026-11-29).

CHARS_PER_TOKEN is 2, not the 4 of `pdf_text.estimate_tokens`: in the first live run (S3-04,
2026-11-29) three multilingual search results were estimated at 15,128 tokens at 4 characters
per token, and Haiku 5.5 counted 24,370 (docs/ISSUES.md I-009 has the same undercount). At 2 the
estimate was about 1.2 times too high, so the check errs on the safe side.

Known limits: the estimate is a character count, so an unusual text can still be undercounted
and a request can end slightly over max_tokens or max_usd; and a model call that has
started cannot be interrupted, so request_timeout_s can be overrun by one call (at most
`[openrouter] timeout_s` per attempt, with retries). The trace records what was really used,
so an overrun is visible.

Tool faults (S3-05): the registry retries a safe tool on 429 / 503 / timeout. Once a tool is
`unavailable` (no retry left), later calls to it in the same request are not run, and the model
gets the same text again, so a model that ignores the text cannot spend more attempts on it.

Side effects (S3-06): `actions` is the side-effect tool's own list of what really happened
(tickets created, declined, already there, input missing). The trace keeps it and counts it in
the totals, because what the model was told can differ from what happened: after a lost
connection the model hears `unavailable` although the ticket was written. A partial result built
by code names every ticket created.

Citations (S3-09, user's choices, 2026-11-29): a model-written answer (the answer, or the
wrap-up) is checked by `agent_citations.check_agent_citations` against what the tools returned
in this request. When a citation fails, one repair call with tools off lists the errors and asks
for the same answer with them fixed, if the limits still allow a call (the check of a wrap-up).
If the repair fails too, or there is no room for it, the last answer is shown with a line added
by code that names the unverified citations (flag, not reject). The trace's `citations` has the
status: `none` (nothing cited), `ok`, `repaired`, `failed`, or `not_checked` (a partial result
built by code, which has no model-written citations). `searches` lists every search_corpus call
with its query, filters, weak_match and best score, so the task runner (S3-14) can see how the
agent searched.

Memory (S3-11, factory_docs.memory): a `MemoryContext` brings the memory block for the
system prompt's `{{memory}}` (long-term facts and the session summary), the earlier turns of
the session as plain question / answer messages between the system prompt and the question,
the sources those earlier answers cited (so citing one again checks out), and the summary call
made before the request. That call is counted in the request's tokens and cost from the start,
so the limits and the stage 3 guard include it. The trace's `memory` section says what was
shown, what was written (`writes`, the remember_fact tool's live list) and what was folded.

Async, S4-04 (decision 32): `run_agent` is a coroutine on an async client (`AsyncOpenRouterClient`)
and an async tool registry, so one event loop serves many requests; the CLI and the task runner
call it through `asyncio.run`. `on_event` (for the service's stream, S4-06) gets an `AgentEvent`
for every model call (`step`), every tool result (`tool`: name, status and duration, never the
content), every text piece of a reply (`token`) and the tokens and cost of every model call that
returned (`usage`, S4-06: the service counts a cancelled request with it). Only with `on_event` is
the reply streamed; without it the request is the stage 3 one (user's choice, 2026-12-10). Tokens
are provisional: a tool step can stream text before its tool calls, and a failed citation check
can replace the answer, so the checked answer is `AgentRun.answer`, not the joined tokens.

Guardrails, S4-13 (factory_docs.guardrails): `canary` (the service passes one per request, the
CLI none) adds one line to the system message, `CANARY_LINE`, so a reply that repeats the system
prompt can be caught by code; the trace keeps only its hash. The trace's `guardrails` lists the
chunks and records the document check flagged in this request (`documents`), in every run. What
is done about a flag or a canary is the service's (service.output_checks).

Spans, S4-16 (factory_docs.tracing): every model call is a `model.call` span with its tokens,
cost, time to the first token, latency and attempts, and each citation check a
`citations.check` span. They record only under a service request's tracer, so a CLI or eval
trace is unchanged; `save_trace` tells that tracer where the trace went, and the spans are
written into it when the request ends.

Every request writes a trace (results/agent/traces/<UTC time>.json, gitignored): the model,
prompt and tool description versions, the limits, each model call (tokens, cost, timing, the
limit check), each tool call (arguments, status, the text sent back, the traceback, duration),
the stop reason and the totals. The traces are under the stage 3 budget guard (decision 29),
and so are the task-set traces of `make eval-agent` in evals/results/agent/runs/ (S3-14).
"""

import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from factory_docs.agent_citations import (
    CitationCheck,
    Seen,
    check_agent_citations,
    flag_line,
    record_ids,
    seen_sources,
)
from factory_docs.config import ROOT, Config, OpenRouterModel, run_params
from factory_docs.cost import tokens_usd
from factory_docs.extract import prompt_info
from factory_docs.guardrails import CANARY_LINE, SUSPICIOUS
from factory_docs.models import AsyncToolChatClient, ModelCallError, ModelResponse, ToolTurn
from factory_docs.prompts import Prompt
from factory_docs.run import RESULTS
from factory_docs.tools import ToolRegistry, ToolResult, error_text
from factory_docs.tracing import saved, span

AGENT = RESULTS / "agent"
TRACES = AGENT / "traces"
EVAL_RUNS = ROOT / "evals" / "results" / "agent" / "runs"  # `make eval-agent` (S3-14), committed
OUTPUT_RESERVE = 1000  # tokens assumed for the next reply in the limit check (untuned)
CHARS_PER_TOKEN = 2  # for the limit check; see the module docstring
CHUNK_ID = re.compile(r"\bD\d{3}-s-\d{4}\b")
MAX_LISTED = 20  # chunk IDs listed in a partial result built by code
NO_MEMORY = "(nothing stored)"  # the memory block of a request with no memory (S3-11)

StopReason = Literal[
    "answered", "max_steps", "max_tokens", "max_usd", "request_timeout", "model_error"
]
LIMIT_REASONS = ("max_steps", "max_tokens", "max_usd", "request_timeout")
CitationStatus = Literal["none", "ok", "repaired", "failed", "not_checked"]
StepKind = Literal["tool_step", "wrap_up", "repair"]
EventKind = Literal["step", "tool", "token", "usage"]

STOP_NOTE = (
    "Stop: this request has reached {limit}. Do not call any more tools. Answer now from the "
    "tool results above: give what you found, say that the answer is partial, and list what "
    "you did not check."
)


REPAIR_NOTE = (
    "The citation check in code found problems in your answer:\n{errors}\n"
    "Write the same answer again with each problem fixed. A chunk citation is "
    '[chunk_id "quote"], with a few words copied character for character from that chunk\'s '
    "text in a tool result above. Cite a registry record as [doc_id] only if a registry result "
    "above lists it. Remove a citation you cannot fix, and the statement it supports if nothing "
    "else supports it. Do not add new facts and do not call tools."
)


@dataclass(frozen=True)
class AgentEvent:
    """What `run_agent` reports to `on_event` while it runs (S4-04; module docstring).

    step: the model call it belongs to (1-based, as in the trace). data: `step` {"kind"};
    `tool` {"name", "status", "duration_s"}; `token` {"kind", "text"}; `usage` {"kind",
    "tokens", "cost_usd", "ttft_s"} after a model call that returned (S4-06)."""

    kind: EventKind
    step: int
    data: dict


EventCallback = Callable[[AgentEvent], Awaitable[None]]


class AgentBudgetExceeded(Exception):
    """The stage 3 logs in results/agent/ already cost `[agent] stop_at_usd` or more."""


@dataclass(frozen=True)
class Limits:
    max_steps: int
    max_tokens: int
    max_usd: float
    request_timeout_s: float

    @classmethod
    def from_config(cls, config: Config) -> "Limits":
        a = config.agent
        return cls(a.max_steps, a.max_tokens, a.max_usd, a.request_timeout_s)

    def with_overrides(self, **values: float | int | None) -> "Limits":
        """The limits with every value that is not None replaced, e.g. from the command line."""
        return replace(self, **{k: v for k, v in values.items() if v is not None})

    def describe(self, reason: str) -> str:
        """The limit in words, for the stop note and a partial result."""
        return {
            "max_steps": f"the step limit of {self.max_steps} model calls",
            "max_tokens": f"the token budget of {self.max_tokens} tokens",
            "max_usd": f"the cost budget of ${self.max_usd:g}",
            "request_timeout": f"the time limit of {self.request_timeout_s:g} s",
        }[reason]


@dataclass(frozen=True)
class Prices:
    """USD per 1M tokens, for the limit check (the totals use the reported cost)."""

    price_in: float
    price_out: float

    @classmethod
    def of(cls, model: OpenRouterModel) -> "Prices":
        return cls(model.price_in_usd_per_mtok, model.price_out_usd_per_mtok)

    def usd(self, prompt_tokens: int, completion_tokens: int) -> float:
        return tokens_usd(prompt_tokens, completion_tokens, self.price_in, self.price_out)


@dataclass(frozen=True)
class MemoryContext:
    """What memory brings to one request (S3-11, factory_docs.memory.memory_context).

    block: the text for the prompt's `{{memory}}`; history: earlier turns as user / assistant
    messages, oldest first; carried: the chunks and records the kept earlier answers cited;
    record: the trace's `memory` section; writes: remember_fact's live list of what it wrote or
    rejected, read when the trace is written; tokens and cost_usd: the summary call."""

    block: str
    history: tuple[dict, ...] = ()
    carried: Seen = field(default_factory=Seen)
    record: dict = field(default_factory=dict)
    writes: Sequence[dict] = ()
    tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True)
class AgentRun:
    answer: str
    stop_reason: StopReason
    partial: bool
    model_calls: int
    tokens: int
    cost_usd: float
    elapsed_s: float
    trace: dict
    citations: CitationStatus = "not_checked"


def response_cost(response: ModelResponse, prices: Prices) -> float:
    """The reported cost, or the price-list cost when the API reported none."""
    if response.cost_usd is not None:
        return response.cost_usd
    return prices.usd(response.prompt_tokens or 0, response.completion_tokens or 0)


def estimate(text: str) -> int:
    """Tokens of a text for the limit check, on the safe side (CHARS_PER_TOKEN)."""
    return len(text) // CHARS_PER_TOKEN


def messages_tokens(messages: list[dict]) -> int:
    return estimate(json.dumps(messages, ensure_ascii=False))


def skipped_result(call_id: str, name: str, arguments: str) -> ToolResult:
    """A tool call that was not run because the request time is up; the model still needs a
    result for every call it asked for."""
    message = "the request time is used up, so this call was not run."
    return ToolResult(
        call_id, name, arguments, "timeout", error_text("timeout", name, message), 0.0
    )


def blocked_result(call_id: str, name: str, arguments: str, content: str) -> ToolResult:
    """A call to a tool that was already unavailable in this request: not run, and the model
    gets the same text again (S3-05; user's choice, 2026-11-29)."""
    detail = "not run: the tool was unavailable earlier in this request"
    return ToolResult(call_id, name, arguments, "unavailable", content, 0.0, detail)


def action_counts(actions: Sequence[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for a in actions:
        counts[a["action"]] = counts.get(a["action"], 0) + 1
    return counts


def partial_from_code(reason_text: str, steps: list[dict], actions: Sequence[dict] = ()) -> str:
    """A partial result without a model call: why it stopped, the tools run, the SDS registry
    records (S3-08) and chunks seen, and every ticket created (S3-06)."""
    results = [r for step in steps for r in step.get("tool_results", [])]
    lines = [f"Stopped early: {reason_text}. The model did not write an answer."]
    created = [a["ticket_id"] for a in actions if a["action"] == "created"]
    if created:
        lines.append(f"Review tickets created: {', '.join(created)}.")
    if not results:
        lines.append("No tool was run.")
        return "\n".join(lines)
    counts: dict[str, dict[str, int]] = {}
    for r in results:
        by_status = counts.setdefault(r["name"], {})
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    runs = "; ".join(
        f"{name} x{sum(s.values())} ({', '.join(f'{n} {st}' for st, n in s.items())})"
        for name, s in counts.items()
    )
    lines.append(f"Tools run: {runs}.")
    chunks = list(
        dict.fromkeys(
            cid for r in results if r["status"] == "ok" for cid in CHUNK_ID.findall(r["content"])
        )
    )
    records = list(dict.fromkeys(d for r in results if r["status"] == "ok" for d in record_ids(r)))
    if records:
        lines.append(f"SDS registry records seen: {', '.join(records)}.")
    if chunks:
        docs = list(dict.fromkeys(cid.split("-")[0] for cid in chunks))
        shown = ", ".join(chunks[:MAX_LISTED])
        more = f" and {len(chunks) - MAX_LISTED} more" if len(chunks) > MAX_LISTED else ""
        lines.append(f"Documents seen: {', '.join(docs)}.")
        lines.append(f"Chunks seen: {shown}{more}.")
    elif not records:
        lines.append("No chunk was found.")
    return "\n".join(lines)


def search_summary(steps: Sequence[dict]) -> list[dict]:
    """Every search_corpus call of a request: the step, the arguments, the status, and for an
    `ok` result the number of hits, the best score and weak_match (S3-09)."""
    searches = []
    for step in steps:
        for r in step.get("tool_results", []):
            if r["name"] != "search_corpus":
                continue
            try:
                arguments = json.loads(r["arguments"] or "{}")
            except json.JSONDecodeError:
                arguments = r["arguments"]
            entry = {"step": step["step"], "arguments": arguments, "status": r["status"]}
            if r["status"] == "ok":
                data = json.loads(r["content"])
                entry |= {
                    "hits": len(data.get("hits", [])),
                    "best_score": data.get("best_score"),
                    "weak_match": data.get("weak_match"),
                }
            searches.append(entry)
    return searches


def model_attrs(response: ModelResponse, prices: Prices) -> dict:
    """What a `model.call` span says about the reply (S4-16): the model that answered, tokens,
    cost, the time to the first token of a streamed call, the successful attempt's latency and
    the number of attempts."""
    return {
        "model": response.response_model,
        "prompt_tokens": response.prompt_tokens,
        "completion_tokens": response.completion_tokens,
        "cost_usd": response_cost(response, prices),
        "ttft_s": response.ttft_s,
        "latency_s": round(response.latency_s, 4),
        "attempts": response.attempts,
    }


def call_record(turn: ToolTurn, cost_usd: float) -> dict:
    record = asdict(turn.response)
    record["cost_usd_counted"] = cost_usd
    record["tool_calls"] = [asdict(c) for c in turn.tool_calls]
    return record


def agent_messages(prompt: Prompt, question: str, memory: MemoryContext | None) -> list[dict]:
    """The system prompt (with the memory block), the earlier turns, then the question. A prompt
    without `{{memory}}` (agent v1-v4) cannot show memory, so it is refused with memory; a
    prompt with it and no memory gets NO_MEMORY."""
    if memory is None:
        if "memory" in prompt.placeholders:
            return prompt.render(question=question, memory=NO_MEMORY)
        return prompt.render(question=question)
    if "memory" not in prompt.placeholders:
        raise ValueError(
            f"prompt {prompt.name} {prompt.version} has no {{{{memory}}}} placeholder, so it "
            "cannot be used with memory (agent v5 or later can)"
        )
    messages = prompt.render(question=question, memory=memory.block)
    return messages[:-1] + [dict(m) for m in memory.history] + messages[-1:]


def with_canary(messages: list[dict], canary: str | None) -> list[dict]:
    """The messages with the canary line at the end of the system message (S4-13); unchanged
    without a canary. A prompt with no system message gets one."""
    if not canary:
        return messages
    line = CANARY_LINE.format(canary=canary)
    if messages and messages[0].get("role") == "system":
        first = dict(messages[0])
        first["content"] = f"{first['content']}\n\n{line}"
        return [first, *messages[1:]]
    return [{"role": "system", "content": line}, *messages]


def guardrails_record(steps: Sequence[dict], canary: str | None) -> dict:
    """The trace's `guardrails` (S4-13): the canary's hash (never the value) and every chunk or
    record the document check flagged, with the tool and call it came from."""
    documents = [
        {"id": flag["id"], "rules": flag["rules"], "tool": r["name"], "call_id": r["call_id"]}
        for step in steps
        for r in step.get("tool_results", [])
        for flag in r.get("flags") or []
    ]
    digest = hashlib.sha256(canary.encode("utf-8")).hexdigest()[:12] if canary else None
    return {"canary_sha256": digest, "flag": SUSPICIOUS, "documents": documents}


def with_carried(seen: Seen, carried: Seen) -> Seen:
    """The sources of this request plus those carried from earlier turns (S3-11)."""
    return Seen({**carried.chunks, **seen.chunks}, carried.records | seen.records)


async def run_agent(
    question: str,
    client: AsyncToolChatClient,
    registry: ToolRegistry,
    prompt: Prompt,
    limits: Limits,
    prices: Prices,
    header: dict | None = None,
    clock: Callable[[], float] = time.monotonic,
    actions: Sequence[dict] = (),
    memory: MemoryContext | None = None,
    on_event: EventCallback | None = None,
    canary: str | None = None,
) -> AgentRun:
    """Answer one question with tools, within the limits; never raises for a model or tool
    failure (the stop reason and the trace say what happened). actions: the side-effect tool's
    live list of what it did (S3-06), read when the trace is written. memory: long-term facts,
    earlier turns and their sources (S3-11); None for a request with no memory. on_event: gets
    the request's events, and makes every model call a streamed one (S4-04). canary: a secret
    for the system message (S4-13; module docstring)."""
    start = clock()
    deadline = start + limits.request_timeout_s
    specs = registry.specs()
    messages = with_canary(agent_messages(prompt, question, memory), canary)
    steps: list[dict] = []
    used_tokens = memory.tokens if memory else 0  # the summary call counts against the limits
    used_usd = memory.cost_usd if memory else 0.0
    history_tokens: int | None = None  # the last call's prompt + completion, as reported
    new_since = 0  # index in messages of the first message the last call did not see
    stop_reason: StopReason | None = None
    answer: str | None = None
    error: str | None = None
    wrap_up = False
    unavailable: dict[str, str] = {}  # tool -> its `unavailable` text, for the rest of the request

    def next_estimate(extra: tuple[dict, ...] = ()) -> int:
        if history_tokens is None:
            prompt_est = messages_tokens(messages + list(extra)) + estimate(
                json.dumps(specs, ensure_ascii=False)
            )
        else:
            prompt_est = history_tokens + messages_tokens(messages[new_since:] + list(extra))
        return prompt_est + OUTPUT_RESERVE

    def check(next_tokens: int, factor: int) -> dict:
        """The limit check before a call: factor 2 for a tool step (room for a wrap-up after
        it), 1 for the wrap-up call itself."""
        next_usd = prices.usd(next_tokens - OUTPUT_RESERVE, OUTPUT_RESERVE)
        elapsed = clock() - start
        reason = None
        if factor == 2 and len(steps) >= limits.max_steps - 1:
            reason = "max_steps"
        elif factor == 1 and len(steps) >= limits.max_steps:
            reason = "max_steps"
        elif elapsed >= limits.request_timeout_s:
            reason = "request_timeout"
        elif used_tokens + factor * next_tokens > limits.max_tokens:
            reason = "max_tokens"
        elif used_usd + factor * next_usd > limits.max_usd:
            reason = "max_usd"
        return {
            "model_calls_before": len(steps),
            "elapsed_s": round(elapsed, 3),
            "used_tokens": used_tokens,
            "used_usd": round(used_usd, 6),
            "next_tokens_estimate": next_tokens,
            "next_usd_estimate": round(next_usd, 6),
            "factor": factor,
            "stop": reason,
        }

    async def call_model(kind: StepKind, tool_choice: str | None = None) -> ToolTurn:
        """One model call for the next step, as a `model.call` span (S4-16; nothing without a
        tracer)"""
        step_no = len(steps) + 1
        with span("model.call", step=step_no, kind=kind) as model_span:
            turn = await model_turn(step_no, kind, tool_choice)
            model_span.set(**model_attrs(turn.response, prices))
        return turn

    async def model_turn(step_no: int, kind: StepKind, tool_choice: str | None) -> ToolTurn:
        """The call itself; streamed, with events, only with on_event."""
        choice = {} if tool_choice is None else {"tool_choice": tool_choice}
        if on_event is None:
            return await client.chat_with_tools(messages, specs, **choice)
        await on_event(AgentEvent("step", step_no, {"kind": kind}))

        async def on_token(text: str) -> None:
            await on_event(AgentEvent("token", step_no, {"kind": kind, "text": text}))

        turn = await client.chat_with_tools(
            messages, specs, **choice, stream=True, on_token=on_token
        )
        r = turn.response
        usage = {
            "kind": kind,
            "tokens": (r.prompt_tokens or 0) + (r.completion_tokens or 0),
            "cost_usd": response_cost(r, prices),
            "ttft_s": r.ttft_s,
        }
        await on_event(AgentEvent("usage", step_no, usage))
        return turn

    def count(turn: ToolTurn) -> float:
        nonlocal used_tokens, used_usd, history_tokens, new_since
        r = turn.response
        cost = response_cost(r, prices)
        used_tokens += (r.prompt_tokens or 0) + (r.completion_tokens or 0)
        used_usd += cost
        if r.prompt_tokens is not None and r.completion_tokens is not None:
            history_tokens = r.prompt_tokens + r.completion_tokens
        else:
            history_tokens = None  # nothing reported: estimate the whole history next time
        new_since = len(messages)
        return cost

    while True:
        limit_check = check(next_estimate(), factor=2)
        if limit_check["stop"]:
            stop_reason = limit_check["stop"]
            break
        try:
            turn = await call_model("tool_step")
        except ModelCallError as e:
            stop_reason, error = "model_error", str(e)
            steps.append(
                {
                    "step": len(steps) + 1,
                    "kind": "tool_step",
                    "limit_check": limit_check,
                    "error": error,
                }
            )
            break
        cost = count(turn)
        step = {
            "step": len(steps) + 1,
            "kind": "tool_step",
            "limit_check": limit_check,
            "call": call_record(turn, cost),
        }
        steps.append(step)
        if not turn.tool_calls:
            stop_reason, answer = "answered", turn.response.content or ""
            break
        messages.append(turn.message)
        results = []
        for call in turn.tool_calls:
            left = deadline - clock()
            if call.name in unavailable:
                result = blocked_result(call.id, call.name, call.arguments, unavailable[call.name])
            elif left <= 0:
                result = skipped_result(call.id, call.name, call.arguments)
            else:
                result = await registry.run(call, timeout_s=left)
                if result.status == "unavailable":
                    unavailable[call.name] = result.content
            results.append(result)
            messages.append(result.message())
            if on_event is not None:
                data = {
                    "name": result.name,
                    "status": result.status,
                    "duration_s": result.duration_s,
                }
                await on_event(AgentEvent("tool", step["step"], data))
        step["tool_results"] = [asdict(r) for r in results]

    if stop_reason in LIMIT_REASONS:
        note = {"role": "user", "content": STOP_NOTE.format(limit=limits.describe(stop_reason))}
        wrap_check = check(next_estimate((note,)), factor=1)
        step = {"step": len(steps) + 1, "kind": "wrap_up", "limit_check": wrap_check}
        if wrap_check["stop"] is None:
            messages.append(note)
            try:
                turn = await call_model("wrap_up", "none")
            except ModelCallError as e:
                step["error"] = str(e)
                steps.append(step)
            else:
                cost = count(turn)
                step["call"] = call_record(turn, cost)
                steps.append(step)
                if turn.response.content:
                    answer, wrap_up = turn.response.content, True
        else:
            step["skipped"] = f"the wrap-up call would not fit: {wrap_check['stop']}"
            steps.append(step)
        if answer is None:
            answer = partial_from_code(limits.describe(stop_reason), steps, actions)
    elif stop_reason == "model_error":
        answer = partial_from_code(f"the model service failed ({error})", steps, actions)

    citation_status: CitationStatus = "not_checked"
    first: CitationCheck | None = None
    final: CitationCheck | None = None
    if stop_reason == "answered" or wrap_up:
        seen = seen_sources(steps)
        if memory is not None:
            seen = with_carried(seen, memory.carried)
        with span("citations.check"):
            first = final = check_agent_citations(answer or "", seen)
        citation_status = "ok" if first.cited else "none"
        if first.errors:
            citation_status = "failed"
            messages.append({"role": "assistant", "content": answer or ""})
            note = {
                "role": "user",
                "content": REPAIR_NOTE.format(errors="\n".join(f"- {e}" for e in first.errors)),
            }
            repair_check = check(next_estimate((note,)), factor=1)
            step = {"step": len(steps) + 1, "kind": "repair", "limit_check": repair_check}
            if repair_check["stop"] is None:
                messages.append(note)
                try:
                    turn = await call_model("repair", "none")
                except ModelCallError as e:
                    step["error"] = str(e)
                else:
                    cost = count(turn)
                    step["call"] = call_record(turn, cost)
                    if turn.response.content:
                        with span("citations.check", repair=True):
                            repaired = check_agent_citations(turn.response.content, seen)
                        answer, final = turn.response.content, repaired
                        if not repaired.errors:
                            citation_status = "repaired"
            else:
                step["skipped"] = f"the repair call would not fit: {repair_check['stop']}"
            steps.append(step)
            if citation_status == "failed":
                answer = f"{answer}\n\n{flag_line(final.errors)}"

    elapsed = round(clock() - start, 3)
    calls = [s["call"] for s in steps if "call" in s]
    trace = {
        "kind": "agent_trace",
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "question": question,
        **(header or {}),
        "prompt": prompt_info(prompt),
        "tools": registry.versions(),
        "tool_timeout_s": registry.timeout_s,
        "tool_retries": {"max_retries": registry.max_retries, "backoff_s": registry.backoff_s},
        "limits": asdict(limits),
        "output_reserve_tokens": OUTPUT_RESERVE,
        "steps": steps,
        "stop_reason": stop_reason,
        "partial": stop_reason != "answered",
        "wrap_up": wrap_up,
        "error": error,
        "answer": answer,
        "citations": {
            "status": citation_status,
            "first": first.summary() if first else None,
            "final": final.summary() if final and final is not first else None,
        },
        "searches": search_summary(steps),
        "actions": list(actions),
        "memory": ({**memory.record, "writes": list(memory.writes)} if memory else None),
        "guardrails": guardrails_record(steps, canary),
        "totals": {
            "model_calls": len(calls),
            "tool_calls": sum(len(s.get("tool_results", [])) for s in steps),
            "searches": sum(
                r["name"] == "search_corpus" for s in steps for r in s.get("tool_results", [])
            ),
            "prompt_tokens": sum(c["prompt_tokens"] or 0 for c in calls),
            "completion_tokens": sum(c["completion_tokens"] or 0 for c in calls),
            "tokens": used_tokens,
            "cost_usd": round(used_usd, 8),  # the summary call (S3-11) included
            "memory_cost_usd": round(memory.cost_usd, 8) if memory else 0.0,
            "elapsed_s": elapsed,
            "actions": action_counts(actions),
        },
    }
    return AgentRun(
        answer=answer,
        stop_reason=stop_reason,
        partial=stop_reason != "answered",
        model_calls=len(calls),
        tokens=used_tokens,
        cost_usd=used_usd,
        elapsed_s=elapsed,
        trace=trace,
        citations=citation_status,
    )


def trace_header(config: Config, model_key: str, faults: Sequence[str] = ()) -> dict:
    """What the trace says about the model (its key, slug and the parameters sent) and which
    tool faults were injected (S3-05; empty in a normal run)."""
    return {
        "model_key": model_key,
        "slug": config.models[model_key].slug,
        "params": run_params(config, model_key),
        "faults": list(faults),
    }


def save_trace(trace: dict, traces_dir: Path = TRACES, name: str | None = None) -> Path:
    """Write one trace as results/agent/traces/<UTC time>.json (or <name>.json, S3-14: the task
    runner names traces after the task); never overwrites a file."""
    traces_dir.mkdir(parents=True, exist_ok=True)
    stamp = name or f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    path = traces_dir / f"{stamp}.json"
    n = 1
    while path.exists():
        n += 1
        path = traces_dir / f"{stamp}_{n}.json"
    path.write_text(json.dumps(trace, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    saved(path)  # S4-16: the request's spans are written into this file when it ends
    return path


def record_spent(record: dict) -> float:
    """The cost of one stage 3 log: an agent trace (totals) or the S3-02 smoke file (calls)."""
    if isinstance(record.get("totals"), dict):
        return record["totals"].get("cost_usd") or 0.0
    calls = record.get("calls") or []
    return sum(((c or {}).get("response") or {}).get("cost_usd") or 0.0 for c in calls)


def spent_in(paths: Iterable[Path]) -> float:
    """Reported cost of these logs (`record_spent` of each JSON object)."""
    total = 0.0
    for path in paths:
        record = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(record, dict):
            total += record_spent(record)
    return total


def logs_under(directory: Path) -> list[Path]:
    """Every JSON log under a directory, none when it does not exist."""
    return list(directory.rglob("*.json")) if directory.exists() else []


def spent_on_agent(agent_dir: Path = AGENT, eval_runs: Path = EVAL_RUNS) -> float:
    """Reported cost of every log under results/agent/ and of every trace of a task-set run in
    evals/results/agent/runs/<run>/traces/ (S3-14; committed, so they are stored once and still
    counted): the stage 3 guard total (decision 29). A run's run.json is not a log. The stage 4
    guard (S4-05) counts results/service/ with the same `spent_in`."""
    paths = logs_under(agent_dir)
    if eval_runs.exists():
        paths += eval_runs.glob("*/traces/*.json")
    return spent_in(paths)


def check_agent_budget(
    config: Config, agent_dir: Path = AGENT, eval_runs: Path = EVAL_RUNS
) -> float:
    """The stage 3 spending so far; raises AgentBudgetExceeded at or over the guard."""
    spent = spent_on_agent(agent_dir, eval_runs)
    if spent >= config.agent.stop_at_usd:
        raise AgentBudgetExceeded(
            f"the stage 3 logs (results/agent/ and the task-set traces) already cost "
            f"${spent:.4f}, the [agent] stop_at_usd guard is ${config.agent.stop_at_usd:.2f}"
        )
    return spent

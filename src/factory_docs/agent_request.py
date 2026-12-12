"""One agent request with everything around the loop (S3-14): tickets, memory, the MCP server.

`make agent` (scripts/agent.py) and the task runner (`make eval-agent`, scripts/eval_agent.py)
both call `ask_agent`, so a task runs exactly as a person's request does. The caller opens the
model client and the retriever (the runner keeps them for every task, so the embedding and
reranker models load once), and checks the stage 3 budget guard. Per request this function:
- builds the review-ticket handler (S3-06) with the confirm policy, request ID and outbox;
- loads long-term memory and the session, folding old turns into the summary when the history
  is over the cap (S3-11; one paid call), and binds remember_fact to the question;
- starts our MCP server with the caller's groups (S3-08) and gives the allowlisted tools to the
  model next to the corpus tools, with the faults injected into every tool (S3-05);
- runs the loop (agent.run_agent), adds the `mcp` block to the trace, saves the trace and, for a
  session, the new turn.

Async since S4-04 (decision 32): the client is the async one (`make_async_client`), the summary
call and the loop are awaited, and the MCP server is an async context manager. The trace and
session files are still written with plain file calls: they are small and local.

The service (S4-07) runs the same function with three options the CLI leaves at None:
- `memory`: where long-term memory and the session live (`MemoryBackend`; the default is the
  stage 3 files under `[memory] dir`, and the service keeps them in Redis);
- `tickets`: the ticket handler, built by the caller (the service defers every ticket to a
  confirm endpoint instead of asking in a terminal);
- `caller`: the API key's name, written to the trace so feedback can check who owns it.

S4-13 adds three more, also None or off in the CLI and the evals, so their requests are
unchanged: `canary` (a secret line in the system message), `warn_documents` (a warning line after
a flagged document result) and `check_output`, the service's output checks. It runs after the
loop and before the trace is saved and the session turn is written, so an answer it withholds
never reaches the session history.

S4-15 (decision 40) adds `fallback`, None in the CLI and the evals: the service's fallback model
and breaker (factory_docs.fallback). With it, the request's client is a `FallbackClient` around
the shared primary client, the limit check prices the model that answers, and the trace gets a
`fallback` block (whether the fallback answered, from which call and why, every model error).

S4-16: the stages around the loop are spans (factory_docs.tracing; nothing without a tracer, so
the CLI and the evals are unchanged): `memory.load`, `memory.summary`, `mcp.start`, `agent`,
`mcp.stop`, `guardrails.output`, `trace.save` and `memory.save`. The MCP server is entered and
left through an `AsyncExitStack`, so its start and its stop are timed apart.
"""

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from factory_docs.agent import (
    TRACES,
    AgentRun,
    EventCallback,
    Limits,
    Prices,
    run_agent,
    save_trace,
    trace_header,
)
from factory_docs.config import Config
from factory_docs.corpus_tools import agent_registry
from factory_docs.fallback import FallbackClient, FallbackSetup
from factory_docs.faults import Fault
from factory_docs.mcp_client import McpConnection, mcp_agent_tools, server_parameters
from factory_docs.memory import (
    LONG_TERM,
    LongTermStore,
    Session,
    add_turn,
    compact,
    load_session,
    memory_context,
    memory_dir_for,
    shown,
    writer_for,
)
from factory_docs.prompts import load_prompt
from factory_docs.retriever import Retriever
from factory_docs.review_tickets import ConfirmPolicy, ReviewTickets, review_tickets_for
from factory_docs.tracing import span


class MemoryBackend(Protocol):
    """Where one request's memory lives (S4-07). open: the long-term store and the session
    (None: no dialog); save: after the run, with the new turn added. location: the trace's
    `memory.dir`."""

    location: str

    async def open(self, session: str | None) -> tuple[LongTermStore, Session | None]: ...

    async def save(self, store: LongTermStore, session: Session | None) -> None: ...


class FileMemory:
    """The stage 3 files: long_term.json and sessions/<name>.json under one folder. The store
    writes its file at once; save writes the session."""

    def __init__(self, memory_dir: Path):
        self.memory_dir = memory_dir
        self.location = shown(memory_dir)

    async def open(self, session: str | None) -> tuple[LongTermStore, Session | None]:
        store = LongTermStore(self.memory_dir / LONG_TERM)
        return store, load_session(self.memory_dir, session) if session else None

    async def save(self, store: LongTermStore, session: Session | None) -> None:
        if session is not None:
            session.save()


def mcp_connection(config: Config, groups: Sequence[str]) -> McpConnection:
    """Our registry server for one request, started with the caller's groups."""
    return McpConnection(server_parameters(groups), config.tools.timeout_s)


@dataclass(frozen=True)
class RequestOptions:
    """How to run one request. None means the config default (groups: `[registry]
    caller_groups`, memory_dir: `[memory] dir`, outbox: `[tools] outbox`, history cap:
    `[memory] history_max_tokens`); session None means no dialog. memory, tickets and caller:
    S4-07, see the module docstring (memory replaces memory_dir when given). S4-12, both None
    in the CLI: trace_extra is merged into the trace header (the service's `pii` block), and
    trace_filter makes the copy that is saved (the service drops chunk text, decision 43);
    `run.trace` itself stays whole, because the session turn and the caller read it after.
    S4-13, the service's: canary, warn_documents and check_output (module docstring);
    check_output gets the run and the ticket handler and returns the run to keep. S4-15, the
    service's: fallback (module docstring)."""

    limits: Limits
    confirm: ConfirmPolicy
    faults: Sequence[Fault] = ()
    request_id: str | None = None
    groups: Sequence[str] | None = None
    session: str | None = None
    history_max_tokens: int | None = None
    memory_dir: Path | None = None
    outbox: Path | None = None
    traces_dir: Path = TRACES
    trace_name: str | None = None  # default: the UTC time (agent.save_trace)
    memory: MemoryBackend | None = None
    tickets: ReviewTickets | None = None
    caller: str | None = None
    trace_extra: dict | None = None
    trace_filter: Callable[[dict], dict] | None = None
    canary: str | None = None
    warn_documents: bool = False
    check_output: Callable[[AgentRun, ReviewTickets], Awaitable[AgentRun]] | None = None
    fallback: FallbackSetup | None = None


@dataclass(frozen=True)
class RequestResult:
    run: AgentRun
    tickets: ReviewTickets
    trace_path: Path
    groups: list[str] = field(default_factory=list)


async def ask_agent(
    question: str,
    config: Config,
    client,
    retriever: Retriever,
    opts: RequestOptions,
    connect: Callable[[Config, Sequence[str]], AbstractAsyncContextManager] = mcp_connection,
    on_event: EventCallback | None = None,
) -> RequestResult:
    """Answer one question as `make agent` does; never raises for a model or tool failure (the
    trace says what happened). Raises ValueError for a bad session name and McpStartError when
    the server does not start. client: the async client (S4-04). connect: starts the MCP server
    (a test passes a fake). on_event: the loop's events, and a streamed reply (S4-04)."""
    settings = config.agent
    groups = list(opts.groups) if opts.groups else list(config.registry.caller_groups)
    prompt = load_prompt(settings.prompt, settings.prompt_version)
    prices = Prices.of(config.models[settings.model])
    switching = None
    if opts.fallback is not None:  # S4-15: the service's fallback model
        client = switching = FallbackClient(client, settings.model, prices, opts.fallback)
        prices = switching.prices
    tickets = opts.tickets or review_tickets_for(
        config, opts.confirm, question, opts.request_id, opts.outbox
    )
    header = trace_header(config, settings.model, [f.describe() for f in opts.faults])
    if opts.caller is not None:
        header["caller"] = opts.caller
    if opts.trace_extra:
        header |= opts.trace_extra
    backend = opts.memory or FileMemory(memory_dir_for(config, opts.memory_dir))
    with span("memory.load"):
        store, session = await backend.open(opts.session)
    compaction = None
    if session is not None:
        cap = opts.history_max_tokens or config.memory.history_max_tokens
        summary_prompt = load_prompt(
            config.memory.summary_prompt, config.memory.summary_prompt_version
        )
        with span("memory.summary"):
            compaction = await compact(
                session, client, summary_prompt, prices, cap, config.memory.summary_max_words
            )
    writer = writer_for(config, store, question, tickets.request_id, session)
    memory = memory_context(
        backend.location, store, writer, session, compaction, config.memory.max_corrections_shown
    )
    async with AsyncExitStack() as stack:
        with span("mcp.start"):
            connection = await stack.enter_async_context(connect(config, groups))
        with agent_registry(
            config,
            retriever,
            tickets,
            opts.faults,
            mcp_tools=mcp_agent_tools(connection, settings.mcp_tools),
            caller_groups=groups,
            memory=writer,
            warn_documents=opts.warn_documents,
        ) as registry:
            listed = [t.name for t in connection.tools]
            with span("agent"):
                run = await run_agent(
                    question,
                    client,
                    registry,
                    prompt,
                    opts.limits,
                    prices,
                    header=header | tickets.header() | {"caller_groups": groups},
                    actions=tickets.actions,
                    memory=memory,
                    on_event=on_event,
                    canary=opts.canary,
                )
            used = [
                r["name"]
                for step in run.trace["steps"]
                for r in step.get("tool_results", [])
                if r["name"] in settings.mcp_tools
            ]
            run.trace["mcp"] = connection.info(list(dict.fromkeys(used))) | {
                "tools_allowed": settings.mcp_tools,
                "tools_ignored": [n for n in listed if n not in settings.mcp_tools],
            }
        with span("mcp.stop"):
            await stack.aclose()
    if switching is not None:
        run.trace["fallback"] = switching.record()
    if opts.check_output is not None:  # before the trace and the session turn (S4-13)
        with span("guardrails.output"):
            run = await opts.check_output(run, tickets)
    with span("trace.save"):
        saved = opts.trace_filter(run.trace) if opts.trace_filter else run.trace
        path = save_trace(saved, opts.traces_dir, opts.trace_name)
    with span("memory.save"):
        if session is not None:
            add_turn(session, question, run, shown(path), memory.carried)
        await backend.save(store, session)
    return RequestResult(run, tickets, path, groups)

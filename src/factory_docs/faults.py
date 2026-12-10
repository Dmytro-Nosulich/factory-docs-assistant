"""Fault injection for the agent's tools, S3-05: `FAULTS=timeout,429,503,schema` (S3-06: `lost`;
S3-08: `closed`).

A fault wraps a tool's handler and replaces what the service behind it returns, so the
registry's retries (tools.py) and response check can be tried without a broken service:
- `timeout`, `429`, `503`: the handler raises `ServiceUnavailable` at once. The timeout is
  simulated (no sleep; user's choice, 2026-11-29): a real sleep past `[tools] timeout_s` would
  hold the registry's single worker thread, so a retry could not run at all.
- `closed` (S3-08): the same, as a service that closed the connection (a dead MCP server).
- `lost` (S3-06): the real handler runs, so a side effect really happens, and then the
  connection is lost: `ServiceUnavailable("lost")` is raised instead of the result. This is the
  "lost connection after the call" case that an idempotency key must survive without a second
  ticket.
- `schema`: the real handler runs, and its response changes format: `doc_id` is renamed to
  `document_id` and `text` is removed, at any depth (every search hit and every chunk). A
  response without those fields is unchanged.

`503:1` fails only the first attempt of each call and then lets it through, so a retry that
recovers can be seen. The attempts are counted per tool and per argument values, so a later
call with the same arguments is not failed again. Without `:n` every attempt fails. Several
faults apply in the order written: in `503:1,schema` the first attempt gets a 503 and the retry
a changed format.

An async handler (an MCP tool, S4-04) gets an async wrapper with the same rules.
"""

import inspect
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, get_args

from pydantic import BaseModel

from factory_docs.tools import ServiceFault, ServiceUnavailable, Tool

BEFORE_FAULTS = tuple(k for k in get_args(ServiceFault) if k != "lost")  # fail before the call
KINDS = (*BEFORE_FAULTS, "lost", "schema")
RENAMED = {"doc_id": "document_id"}
REMOVED = frozenset({"text"})


@dataclass(frozen=True)
class Fault:
    kind: str  # one of KINDS
    first_attempts: int | None = None  # fail only the first n attempts of a call; None: all

    def describe(self) -> str:
        return self.kind if self.first_attempts is None else f"{self.kind}:{self.first_attempts}"


def parse_faults(text: str | None) -> list[Fault]:
    """`timeout,429,503,schema`, each optionally with `:n`; empty or None: no faults."""
    faults = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        kind, _, count = part.partition(":")
        if kind not in KINDS:
            raise ValueError(f"unknown fault {kind!r}; the faults are: {', '.join(KINDS)}")
        if count and not (count.isdigit() and int(count) > 0):
            raise ValueError(f"{part!r}: the count after ':' must be a positive whole number")
        faults.append(Fault(kind, int(count) if count else None))
    return faults


def change_format(data: Any) -> Any:
    """The response as a service that renamed one field and removed another would send it."""
    if isinstance(data, dict):
        return {RENAMED.get(k, k): change_format(v) for k, v in data.items() if k not in REMOVED}
    if isinstance(data, list):
        return [change_format(v) for v in data]
    return data


def arguments_key(args: Any) -> str:
    """The argument values as one string: a model for our tools, a plain dict for an MCP
    tool (S3-08)."""
    if isinstance(args, BaseModel):
        return args.model_dump_json()
    return json.dumps(args, sort_keys=True, ensure_ascii=False)


def wrap(handler: Callable[[Any], Any], fault: Fault, name: str) -> Callable[[Any], Any]:
    counts: dict[str, int] = {}
    lock = threading.Lock()

    def strikes(args: Any) -> bool:
        """Whether this attempt fails; counts attempts per argument values."""
        if fault.first_attempts is None:
            return True
        key = arguments_key(args)
        with lock:
            counts[key] = counts.get(key, 0) + 1
            return counts[key] <= fault.first_attempts

    def fail(kind: str) -> ServiceUnavailable:
        return ServiceUnavailable(kind, f"injected fault {fault.describe()} in {name}")

    def changed(result: Any, args: Any) -> Any:
        """The result after the real call: its format changed (`schema`), or lost (`lost`)."""
        if fault.kind == "schema":
            if not strikes(args):
                return result
            if isinstance(result, BaseModel):
                result = result.model_dump(mode="json")
            return change_format(result)
        if strikes(args):  # lost
            raise fail("lost")
        return result

    if inspect.iscoroutinefunction(handler):

        async def faulty_async(args: Any) -> Any:
            if fault.kind in ("schema", "lost"):
                return changed(await handler(args), args)
            if strikes(args):
                raise fail(fault.kind)
            return await handler(args)

        return faulty_async

    def faulty(args: Any) -> Any:
        if fault.kind in ("schema", "lost"):
            return changed(handler(args), args)
        if strikes(args):
            raise fail(fault.kind)
        return handler(args)

    return faulty


def with_faults(tools: Sequence[Tool], faults: Sequence[Fault]) -> list[Tool]:
    """The tools with every fault wrapped around every handler; the first fault written is the
    outermost, so it acts first."""
    wrapped = []
    for tool in tools:
        handler = tool.handler
        for fault in reversed(faults):
            handler = wrap(handler, fault, tool.name)
        wrapped.append(replace(tool, handler=handler))
    return wrapped

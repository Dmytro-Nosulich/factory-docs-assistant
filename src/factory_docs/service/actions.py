"""Review tickets through the API (S4-07, decision 39): the `defer` confirm policy.

The API has no terminal to ask "Create this ticket? [y/N]", so the ticket tool never writes
during the agent request. Instead:
1. `DeferredTickets.create` runs the stage 3 checks (a missing product or reason is
   `needs_input`; the idempotency key from the request ID and the product), then stores a
   pending action in Redis and tells the model `pending_confirmation`: the ticket is not created
   and waits for the user. The response lists it in `pending_actions`.
2. The user calls `POST /v1/actions/{id}/confirm` (the ticket is appended to the outbox) or
   `/reject` (nothing is written). Both are code, with no model call, so text in a document or a
   tool result can never confirm an action: only the holder of the API key can.

Idempotency moves to Redis `SET NX` (this closes the stage 3 check-then-append race):
- `ticket:<idempotency key>` points to the one action for that key. The action is written
  first and lives a minute longer than the pointer, so a pointer always finds its action. Asking
  the same question again (or the model calling the tool twice) finds the same pending action,
  or `already_exists` once it was confirmed, or `declined` once it was rejected.
- `decision:<action ID>` holds `confirmed` or `rejected`; the first decision wins. A second
  confirm is `already_exists` with the same ticket ID, and one outbox line is written however
  many confirms arrive at once. A confirm after a reject (or the reverse) is 409.
- A pending action expires after `[api] action_ttl_hours`; a confirmed one is kept (no TTL),
  so `already_exists` holds as long as the outbox line does.

The request ID is a hash of the API key's name and the question, so two keys never share an
idempotency key. Known limit: the decision is stored before the outbox line is written, so a
crash between the two leaves a confirmed action with no ticket line (at most once, chosen over
a possible duplicate).
"""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from redis.asyncio import Redis

from factory_docs.memory import Clock, stamp, utc_now
from factory_docs.review_tickets import (
    CreateReviewTicketArgs,
    Outbox,
    ReviewTickets,
    TicketPreview,
    TicketResult,
    already_exists_message,
    request_id_for,
    ticket_record,
)
from factory_docs.service.errors import ApiError
from factory_docs.service.state import Keys

ACTION_ID = re.compile(r"^[0-9a-f]{32}$")
POINTER_MARGIN_S = 60  # the action outlives its ticket pointer by this much
CONFIRMED, REJECTED = "confirmed", "rejected"


class Defer:
    """The confirm policy the service reports in the trace (`confirm_policy: defer`). It is
    never asked: DeferredTickets stores a pending action instead."""

    name = "defer"

    def __call__(self, preview: TicketPreview) -> bool:
        raise RuntimeError("a deferred ticket is confirmed through the API, not in the request")


def service_request_id(caller: str, question: str) -> str:
    """The stage 3 request ID (a hash of the question), with the API key's name in it."""
    return request_id_for(f"{caller}\n{question}")


def status_of(action: dict) -> str:
    return {CONFIRMED: "created", REJECTED: "rejected"}.get(action.get("decision"), "pending")


@dataclass
class ActionStore:
    """The pending actions of one API key in Redis."""

    redis: Redis
    keys: Keys
    ttl_s: int
    outbox: Outbox
    caller: str
    clock: Clock = utc_now

    async def get(self, action_id: str) -> dict | None:
        """The action with its decision (None: unknown, expired or another key's)."""
        if not ACTION_ID.match(action_id):
            return None
        raw = await self.redis.get(self.keys.action(action_id))
        if raw is None:
            return None
        action = json.loads(raw)
        action["decision"] = await self.redis.get(self.keys.decision(action_id))
        return action

    async def defer(
        self, preview: TicketPreview, request_id: str, question: str, trace_id: str | None
    ) -> tuple[dict, bool]:
        """The action for this ticket: a new pending one (True), or the one its idempotency key
        already has (False)."""
        now = self.clock()
        action_id = uuid4().hex
        action = {
            "action_id": action_id,
            "tool": "create_review_ticket",
            "ticket_id": preview.ticket_id,
            "idempotency_key": preview.idempotency_key,
            "product_name": preview.product_name,
            "reason": preview.reason,
            "priority": preview.priority,
            "chunk_ids": list(preview.chunk_ids),
            "request_id": request_id,
            "question": question,
            "trace_id": trace_id,
            "created_at": stamp(now),
            "expires_at": stamp(now + timedelta(seconds=self.ttl_s)),
        }
        action_key = self.keys.action(action_id)
        await self.redis.set(action_key, json.dumps(action), ex=self.ttl_s + POINTER_MARGIN_S)
        pointer = self.keys.ticket(preview.idempotency_key)
        if await self.redis.set(pointer, action_id, nx=True, ex=self.ttl_s):
            return action | {"decision": None}, True
        await self.redis.delete(action_key)  # lost the race: the existing action counts
        existing = await self.get(await self.redis.get(pointer) or "")
        if existing is None:
            raise RuntimeError("a ticket pointer without its action")
        return existing, False

    async def confirm(self, action_id: str) -> tuple[dict, str]:
        """Write the ticket: (`created` the first time, `already_exists` after). 404 for an
        unknown action, 409 for a rejected one."""
        action = await self.found(action_id)
        if await self.redis.set(self.keys.decision(action_id), CONFIRMED, nx=True):
            preview = TicketPreview(
                action["ticket_id"],
                action["idempotency_key"],
                action["product_name"],
                action["reason"],
                action["priority"],
                action["chunk_ids"],
                str(self.outbox.path),
            )
            record = ticket_record(
                preview, action["request_id"], action["question"], f"api:{self.caller}"
            )
            await asyncio.to_thread(self.outbox.append, record | {"action_id": action_id})
            action |= {"decided_at": stamp(self.clock()), "expires_at": None}
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.set(self.keys.action(action_id), json.dumps(action))  # kept: no TTL
                pipe.persist(self.keys.ticket(action["idempotency_key"]))
                await pipe.execute()
            return action | {"decision": CONFIRMED}, "created"
        action = await self.found(action_id)
        if action["decision"] == CONFIRMED:
            return action, "already_exists"
        raise ApiError(409, "action_rejected", "This action was rejected; it cannot be confirmed.")

    async def reject(self, action_id: str) -> tuple[dict, str]:
        """Drop the action (`rejected`, also the second time). 409 for a confirmed one."""
        action = await self.found(action_id)
        ttl = max(1, await self.redis.ttl(self.keys.action(action_id)))
        if await self.redis.set(self.keys.decision(action_id), REJECTED, nx=True, ex=ttl):
            return action | {"decision": REJECTED, "decided_at": stamp(self.clock())}, "rejected"
        action = await self.found(action_id)
        if action["decision"] == REJECTED:
            return action, "rejected"
        raise ApiError(409, "action_confirmed", "This action was confirmed; it cannot be rejected.")

    async def found(self, action_id: str) -> dict:
        action = await self.get(action_id)
        if action is None:
            raise ApiError(404, "action_not_found", "No such action for this API key.")
        return action


class DeferredTickets(ReviewTickets):
    """The ticket handler of one API request: steps 1 and 2 of review_tickets, then a pending
    action instead of a confirmation (module docstring). `pending` is what the response lists."""

    def __init__(
        self,
        outbox: Outbox,
        request_id: str,
        question: str,
        store: ActionStore,
        trace_id: str | None = None,
    ):
        super().__init__(outbox=outbox, confirm=Defer(), request_id=request_id, question=question)
        self.store = store
        self.trace_id = trace_id
        self.pending: list[dict] = []

    async def create(self, args: CreateReviewTicketArgs) -> TicketResult:
        key = self.key_for(args)
        action, new = await self.store.defer(
            self.preview(args, key), self.request_id, self.question, self.trace_id
        )
        status = status_of(action)
        if status == "created":
            self.actions.append({"action": "already_exists", "ticket_id": action["ticket_id"]})
            return self.result(
                args,
                key,
                "already_exists",
                action["ticket_id"],
                already_exists_message(action["decided_at"]),
            )
        if status == "rejected":
            self.actions.append({"action": "declined", "ticket_id": action["ticket_id"]})
            return self.result(
                args,
                key,
                "declined",
                None,
                "The user rejected this ticket, so it was not created. Do not call "
                "create_review_ticket again for it, and do not say that a ticket was created.",
            )
        if all(p["action_id"] != action["action_id"] for p in self.pending):
            self.pending.append(action)
        self.actions.append(
            {
                "action": "deferred",
                "action_id": action["action_id"],
                "ticket_id": action["ticket_id"],
                "new": new,
            }
        )
        return self.result(
            args,
            key,
            "pending_confirmation",
            None,
            "The ticket is not created yet: it waits until the user confirms or rejects it in the "
            "app. Tell the user that it waits for their confirmation. Do not call "
            "create_review_ticket again for it, and never say that a ticket was created.",
        )

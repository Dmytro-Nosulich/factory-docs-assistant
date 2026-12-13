"""Fault injection for model calls, S4-15 (decision 40): `MODEL_FAULTS=timeout|429|503|tls[:n]`.

The model-call twin of `FAULTS` for tools (factory_docs.faults, S3-05). A fault sits in the
HTTP transport under the async OpenRouter client, so the client's real status check, retries,
backoff and stream reading all run, as they would against a failing provider:
- `503`: the reply is HTTP 503;
- `429`: the reply is HTTP 429 (no Retry-After, so the client's own backoff applies);
- `timeout`: `httpx.ReadTimeout` is raised at once. The wait is simulated, as for tool faults:
  a real 60 s wait per attempt would only make a live check slow;
- `tls` (S4-26): a raw `ssl.SSLError`, as a broken TLS record from the provider raised it in the
  S4-20 benchmark (T16, `SSLV3_ALERT_BAD_RECORD_MAC`). httpx wraps only what its own transport
  raises, so this one reaches the client unwrapped, as the real one did.

`503:1` fails only the first attempt of each call and then lets it through, so a retry that
recovers can be seen. Attempts are counted per request body, so a retry of the same call counts
as its next attempt, and another call (a new step has a longer history) starts again. Without
`:n` every attempt fails. Several faults apply in the order written.

The service and the worker read two variables (`fault_transport_from_env`): `MODEL_FAULTS` for
the primary model and `FALLBACK_FAULTS` for the fallback, so "both models down" can be run live.
Only a POST to `/chat/completions` is touched; nothing else goes through this client.
"""

import hashlib
import os
import ssl
import threading
from dataclasses import dataclass

import httpx

KINDS = ("timeout", "429", "503", "tls")
PRIMARY_ENV = "MODEL_FAULTS"
FALLBACK_ENV = "FALLBACK_FAULTS"
CHAT_PATH = "/chat/completions"


@dataclass(frozen=True)
class ModelFault:
    kind: str  # one of KINDS
    first_attempts: int | None = None  # fail only the first n attempts of a call; None: all

    def describe(self) -> str:
        return self.kind if self.first_attempts is None else f"{self.kind}:{self.first_attempts}"


def parse_model_faults(text: str | None) -> list[ModelFault]:
    """`timeout,429,503`, each optionally with `:n`; empty or None: no faults."""
    faults = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        kind, _, count = part.partition(":")
        if kind not in KINDS:
            raise ValueError(f"unknown model fault {kind!r}; the faults are: {', '.join(KINDS)}")
        if count and not (count.isdigit() and int(count) > 0):
            raise ValueError(f"{part!r}: the count after ':' must be a positive whole number")
        faults.append(ModelFault(kind, int(count) if count else None))
    return faults


class FaultTransport(httpx.AsyncBaseTransport):
    """An async transport that fails chat requests as the faults say, and passes everything
    else to `inner` (the real network transport, or a test's MockTransport)."""

    def __init__(self, faults: list[ModelFault], inner: httpx.AsyncBaseTransport | None = None):
        self.faults = list(faults)
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.counts: dict[tuple[int, str], int] = {}  # (fault index, body hash) -> attempts
        self.lock = threading.Lock()
        self.injected = 0  # attempts failed so far, for tests and logs

    def describe(self) -> list[str]:
        return [f.describe() for f in self.faults]

    def _strikes(self, index: int, fault: ModelFault, body_hash: str) -> bool:
        if fault.first_attempts is None:
            return True
        with self.lock:
            key = (index, body_hash)
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key] <= fault.first_attempts

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith(CHAT_PATH):
            body_hash = hashlib.sha256(await request.aread()).hexdigest()
            for index, fault in enumerate(self.faults):
                if not self._strikes(index, fault, body_hash):
                    continue
                self.injected += 1
                message = f"injected model fault {fault.describe()}"
                if fault.kind == "timeout":
                    raise httpx.ReadTimeout(message, request=request)
                if fault.kind == "tls":
                    raise ssl.SSLError(1, f"[SSL: SSLV3_ALERT_BAD_RECORD_MAC] {message}")
                status = int(fault.kind)
                return httpx.Response(
                    status, json={"error": {"code": status, "message": message}}, request=request
                )
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def fault_transport_from_env(variable: str) -> FaultTransport | None:
    """A FaultTransport for the faults in this environment variable, or None when it is unset
    or empty. A bad value raises ValueError, so the process does not start with a typo."""
    faults = parse_model_faults(os.environ.get(variable))
    return FaultTransport(faults) if faults else None

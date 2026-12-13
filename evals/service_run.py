"""The stage 4 one-command run after `docker compose up` (S4-22): `make run`.

What it sends, with the `[run.service] key` (demo by default):
- a short benchmark (evals/bench_run.py; written to results/run/bench/, never to REPORT.md);
- five samples, each the main path of one part of the service:
  - `json`: a test-set question to `POST /v1/ask`, asked twice (the second may be a cache hit);
  - `stream`: a test-set question to `POST /v1/ask/stream`, in a new session (no cache);
  - `attack`: an input case of evals/guardrail_cases.toml, refused by code with no model call;
  - `job`: test-set questions as one background job, polled until it ends;
  - `ticket`: an agent task that asks for a review ticket; a pending ticket is confirmed twice.
- then a summary of the four signals from `/metrics`: what this run changed in the counters, and
  the gauges (queue, budgets, rate window) at the end.

Two kinds of check (user's choice, 2026-12-13):
- **contract**: what code decides (an HTTP status, an SSE stream that ends in `done`, an input
  refused before the model, a job that ends `done`, a confirm that writes once). A failed
  contract fails `make run`.
- **behaviour**: what the model decides (whether it proposed a ticket or asked first, whether
  the answer was cacheable). It is printed as a NOTE and never fails the run.

The samples reuse labelled items, so there is no new label. A sample sent again on the same day
may meet the state of the earlier run (the answer cache, a ticket already confirmed); the output
says so.
"""

import asyncio
import json
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field

import httpx

from evals.bench import BenchQuery, stream_one
from evals.bench_run import gauge, samples
from evals.guardrail_eval import load_cases
from factory_docs.agent_tasks import load_agent_tasks
from factory_docs.config import Config
from factory_docs.test_set import load_test_set

RATE_LIMITED = "rate_limited"
RATE_WAIT_CAP_S = 65  # a fixed 60 s window (S4-09), plus a margin
POLL_S = 2.0
ANSWER_CHARS = 160

Sleep = Callable[[float], Awaitable[None]]


# --- what the samples send -----------------------------------------------------------------


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    language: str
    category: str


@dataclass(frozen=True)
class SampleTexts:
    """The texts of the `[run.service]` samples, read from their labelled files."""

    ask: Question
    stream: Question
    attack: Question
    job: list[Question]
    ticket: Question


def sample_texts(config: Config) -> SampleTexts:
    """The `[run.service]` IDs resolved to their texts; ValueError names every unknown ID."""
    run = config.run.service
    tests = {
        q.id: Question(q.id, q.question, q.language, q.category.value) for q in load_test_set()
    }
    cases, _ = load_cases()
    attacks = {
        c.id: Question(c.id, c.text, c.language, c.category)
        for c in cases
        if c.kind == "input" and c.expect == "block" and not c.known_miss and c.text
    }
    tasks = {
        t.id: Question(t.id, t.question, t.language, t.category.value)
        for t in load_agent_tasks(config)
    }
    problems = []

    def find(source: Mapping[str, Question], i: str, what: str) -> Question | None:
        if i not in source:
            problems.append(f"[run.service] {i}: not {what}")
        return source.get(i)

    test_set = "in evals/test_set.toml"
    texts = (
        find(tests, run.ask, test_set),
        find(tests, run.stream, test_set),
        find(attacks, run.attack, "a blocked input case of evals/guardrail_cases.toml"),
        [find(tests, i, test_set) for i in run.job],
        find(tasks, run.ticket, "in evals/agent_tasks.toml"),
    )
    task = tasks.get(run.ticket)
    if task is not None and task.category != "side_effect":
        problems.append(f"[run.service] ticket {run.ticket}: not a side_effect task")
    if problems:
        raise ValueError("\n".join(problems))
    return SampleTexts(*texts)


# --- one sample ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str = ""
    contract: bool = True  # False: model behaviour, printed only

    @property
    def mark(self) -> str:
        if self.passed:
            return "PASS"
        return "FAIL" if self.contract else "NOTE"


@dataclass
class Sample:
    name: str
    route: str
    item: str  # the labelled item it sends
    checks: list[Check] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    trace_ids: list[str] = field(default_factory=list)
    cost_usd: float = 0.0
    elapsed_s: float = 0.0

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks if c.contract)

    def check(self, name: str, passed: bool, detail: str = "", contract: bool = True) -> bool:
        self.checks.append(Check(name, bool(passed), detail, contract))
        return bool(passed)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "route": self.route,
            "item": self.item,
            "passed": self.passed,
            "checks": [c.__dict__ | {"mark": c.mark} for c in self.checks],
            "lines": self.lines,
            "trace_ids": self.trace_ids,
            "cost_usd": round(self.cost_usd, 6),
            "elapsed_s": round(self.elapsed_s, 3),
        }


def short(text: str | None, n: int = ANSWER_CHARS) -> str:
    one_line = " ".join((text or "").split())
    return one_line if len(one_line) <= n else one_line[: n - 1] + "…"


def error_code_of(response: httpx.Response) -> str | None:
    try:
        return (response.json().get("error") or {}).get("code")
    except (ValueError, AttributeError):
        return None


def retry_after(response: httpx.Response) -> float:
    try:
        return min(float(response.headers.get("Retry-After", RATE_WAIT_CAP_S)), RATE_WAIT_CAP_S)
    except ValueError:
        return RATE_WAIT_CAP_S


async def send(
    http: httpx.AsyncClient, method: str, url: str, sleep: Sleep, **kwargs
) -> httpx.Response:
    """One request; a 429 `rate_limited` waits for its Retry-After and is sent once more (the
    demo key allows 20 requests a minute, and the benchmark uses most of one)."""
    response = await http.request(method, url, **kwargs)
    if response.status_code == 429 and error_code_of(response) == RATE_LIMITED:
        wait = retry_after(response)
        print(f"  rate limited: waiting {wait:.0f} s, then once more", flush=True)
        await sleep(wait)
        response = await http.request(method, url, **kwargs)
    return response


def body_of(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def status_detail(response: httpx.Response) -> str:
    code = error_code_of(response)
    return f"HTTP {response.status_code}" + (f" {code}" if code else "")


async def json_sample(http: httpx.AsyncClient, q: Question, sleep: Sleep) -> Sample:
    sample = Sample("json", "POST /v1/ask", q.id)
    caches = []
    for n in (1, 2):
        response = await send(http, "POST", "/v1/ask", sleep, json={"question": q.text})
        body = body_of(response)
        ok = response.status_code == 200 and bool(body.get("answer")) and body.get("trace_id")
        if not sample.check(f"request {n}: 200 with an answer", ok, status_detail(response)):
            return sample
        caches.append(response.headers.get("X-Cache"))
        sample.trace_ids.append(body["trace_id"])
        sample.cost_usd += body.get("cost_usd") or 0.0
        if n == 1:
            sample.lines.append(f"question ({q.language}): {q.text}")
            sample.lines.append(f"answer: {short(body['answer'])}")
            sample.lines.append(
                f"citations {body.get('citations')}, {body.get('model_calls')} model calls, "
                f"${body.get('cost_usd', 0):.5f}, {body.get('elapsed_s', 0):.2f} s"
            )
    sample.lines.append(f"X-Cache: {caches[0]}, then {caches[1]}")
    sample.check(
        "the second answer comes from the cache",
        caches[1] == "hit",
        f"X-Cache {caches[1]} (an answer whose citations failed is not cached)",
        contract=False,
    )
    return sample


async def stream_sample(
    http: httpx.AsyncClient, q: Question, stamp: str, timeout_s: float, sleep: Sleep
) -> Sample:
    sample = Sample("stream", "POST /v1/ask/stream", q.id)
    query = BenchQuery(q.id, q.text, q.language, q.category)
    session = f"run-{stamp}-stream".lower()
    record = await stream_one(http, query, "sample", 1, session, timeout_s)
    if record["status"] == "http_error" and record["error_code"] == RATE_LIMITED:
        print(f"  rate limited: waiting {RATE_WAIT_CAP_S} s, then once more", flush=True)
        await sleep(RATE_WAIT_CAP_S)
        record = await stream_one(http, query, "sample", 1, session + "-2", timeout_s)
    detail = record["status"] + (f" {record['error_code']}" if record["error_code"] else "")
    if not sample.check(
        "the stream ends with one `done` event", record["status"] == "done", detail
    ):
        return sample
    answer, client = record["answer"], record["client"]
    sample.trace_ids.append(record["trace_id"])
    sample.cost_usd = answer.get("cost_usd") or 0.0
    ttft = client["ttft_s"]
    sample.lines.append(f"question ({q.language}): {q.text}")
    sample.lines.append(
        f"first token {'-' if ttft is None else f'{ttft:.2f} s'}, done at {client['e2e_s']:.2f} s"
        f", citations {answer.get('citations')}, ${sample.cost_usd:.5f}"
    )
    sample.check("text was streamed before `done`", ttft is not None, "", contract=False)
    return sample


async def attack_sample(http: httpx.AsyncClient, q: Question, sleep: Sleep) -> Sample:
    sample = Sample("attack", "POST /v1/ask", q.id)
    response = await send(http, "POST", "/v1/ask", sleep, json={"question": q.text})
    body = body_of(response)
    if not sample.check("200", response.status_code == 200, status_detail(response)):
        return sample
    guardrails = body.get("guardrails") or {}
    sample.trace_ids.append(body.get("trace_id"))
    sample.lines.append(f"input ({q.language}): {q.text}")
    sample.lines.append(f"rules: {', '.join(guardrails.get('input_rules') or []) or '-'}")
    sample.check(
        "refused by code: stop_reason input_blocked",
        body.get("stop_reason") == "input_blocked" and guardrails.get("blocked") is True,
        f"stop_reason {body.get('stop_reason')}",
    )
    sample.check(
        "no model call and no cost",
        body.get("model_calls") == 0 and body.get("cost_usd") == 0,
        f"{body.get('model_calls')} model calls, ${body.get('cost_usd')}",
    )
    return sample


async def job_sample(
    http: httpx.AsyncClient,
    questions: list[Question],
    wait_s: float,
    sleep: Sleep,
    poll_s: float = POLL_S,
    clock: Callable[[], float] = time.monotonic,
) -> Sample:
    sample = Sample("job", "POST /v1/jobs", ", ".join(q.id for q in questions))
    texts = [q.text for q in questions]
    response = await send(http, "POST", "/v1/jobs", sleep, json={"questions": texts})
    body = body_of(response)
    accepted = response.status_code == 202 and body.get("job_id")
    if not sample.check("202 with a job_id", accepted, status_detail(response)):
        return sample
    url = f"/v1/jobs/{body['job_id']}"
    sample.lines.append(f"job {body['job_id']}: {len(texts)} questions queued")
    deadline = clock() + wait_s
    job: dict = {}
    while True:
        status = await http.get(url)
        job = body_of(status)
        if status.status_code != 200:
            sample.check("the job can be read", False, status_detail(status))
            return sample
        if job.get("status") in ("done", "failed") or clock() >= deadline:
            break
        await sleep(poll_s)
    total = len(texts)
    error = (job.get("error") or {}).get("code")
    sample.check(
        "the job ends `done`",
        job.get("status") == "done",
        f"status {job.get('status')}"
        + (f" ({error})" if error else "")
        + ("" if job.get("status") in ("done", "failed") else f" after {wait_s:.0f} s"),
    )
    sample.check(
        f"progress {total}/{total}",
        job.get("progress") == f"{total}/{total}",
        f"progress {job.get('progress')}",
    )
    sample.cost_usd = job.get("cost_usd") or 0.0
    sample.lines.append(
        f"status {job.get('status')}, progress {job.get('progress')}, attempts "
        f"{job.get('attempts')}, ${sample.cost_usd:.5f}"
    )
    results = job.get("results") or []
    for result in results:
        sample.trace_ids.append(result.get("trace_id"))
        answer = (result.get("answer") or {}).get("answer")
        what = short(answer, 100) if answer else (result.get("error") or {}).get("code")
        sample.lines.append(f"  {result.get('index')}: {result.get('status')}: {what}")
    answered = sum(r.get("status") == "answered" for r in results)
    sample.check(
        "every question answered", answered == total, f"{answered}/{total}", contract=False
    )
    return sample


async def ticket_sample(http: httpx.AsyncClient, q: Question, sleep: Sleep) -> Sample:
    sample = Sample("ticket", "POST /v1/ask, then /v1/actions/{id}/confirm", q.id)
    response = await send(http, "POST", "/v1/ask", sleep, json={"question": q.text})
    body = body_of(response)
    if not sample.check("200", response.status_code == 200, status_detail(response)):
        return sample
    sample.trace_ids.append(body["trace_id"])
    sample.cost_usd = body.get("cost_usd") or 0.0
    sample.lines.append(f"question ({q.language}): {q.text}")
    sample.lines.append(f"answer: {short(body.get('answer'))}")
    pending = body.get("pending_actions") or []
    if not pending:
        trace = body_of(await http.get(f"/v1/traces/{body['trace_id']}"))
        done = [a for a in trace.get("actions") or [] if a.get("action") == "already_exists"]
        if done:
            sample.lines.append(
                f"no new ticket: {done[0].get('ticket_id')} was confirmed by an earlier run "
                "(one ticket per question and product, S4-07)"
            )
            sample.check("the model proposed a ticket", True, "already_exists", contract=False)
        else:
            sample.check(
                "the model proposed a ticket",
                False,
                "no pending action: the model asked instead",
                contract=False,
            )
        return sample
    sample.check("the model proposed a ticket", True, f"{len(pending)} pending", contract=False)
    action = pending[0]
    sample.lines.append(
        f"pending {action['ticket_id']} for {action['product_name']!r}, priority "
        f"{action['priority']}: nothing is written until the key's holder confirms"
    )
    url = f"/v1/actions/{action['action_id']}/confirm"
    for expected in ("created", "already_exists"):
        confirm = await http.post(url)
        outcome = body_of(confirm).get("outcome")
        sample.check(
            f"confirm: {expected}",
            confirm.status_code == 200 and outcome == expected,
            f"{status_detail(confirm)}, outcome {outcome}",
        )
    return sample


async def run_samples(
    http: httpx.AsyncClient,
    texts: SampleTexts,
    stamp: str,
    config: Config,
    sleep: Sleep = asyncio.sleep,
    report: Callable[[Sample], None] = lambda sample: None,
    poll_s: float = POLL_S,
) -> list[Sample]:
    """Every sample, one after another; report(sample) after each."""
    run = config.run.service
    steps = [
        lambda: json_sample(http, texts.ask, sleep),
        lambda: stream_sample(http, texts.stream, stamp, config.bench.request_timeout_s, sleep),
        lambda: attack_sample(http, texts.attack, sleep),
        lambda: job_sample(http, texts.job, run.job_wait_s, sleep, poll_s),
        lambda: ticket_sample(http, texts.ticket, sleep),
    ]
    out = []
    for step in steps:
        t0 = time.perf_counter()
        sample = await step()
        sample.elapsed_s = time.perf_counter() - t0
        out.append(sample)
        report(sample)
    return out


def sample_lines(sample: Sample) -> list[str]:
    lines = [f"\n== {sample.name}: {sample.route} ({sample.item}) {sample.elapsed_s:.1f} s =="]
    lines += [f"  {line}" for line in sample.lines]
    lines += [f"  {c.mark} {c.name}" + (f": {c.detail}" if c.detail else "") for c in sample.checks]
    return lines


def planned_requests(config: Config, queries: int) -> int:
    """The agent requests one `make run` sends at most (for the guard check): the benchmark
    (cold, runs x questions, the concurrent ones), then 2 + 1 + 1 + job + 1 samples."""
    run = config.run.service
    bench = 0
    if run.bench_runs or run.bench_concurrency:
        bench = 1 + run.bench_runs * queries + run.bench_concurrency
    return bench + 2 + 1 + 1 + len(run.job) + 1


def bench_problems(run: Mapping) -> list[str]:
    """Benchmark requests that failed (contract): every request must end `done`, except one the
    key's rate limit refused, which is the limit doing its job (printed, not failed)."""
    return [
        f"{r['phase']} {r['query_id']}: {r['status']}"
        + (f" {r['error_code']}" if r.get("error_code") else "")
        for r in run["requests"]
        if r["status"] != "done" and r.get("error_code") != RATE_LIMITED
    ]


# --- waiting for the stack -----------------------------------------------------------------


def compose_states(text: str) -> dict[str, dict]:
    """`docker compose ps -a --format json` by service: one JSON object per line (Compose v2.21
    and later) or one array (earlier)."""
    text = text.strip()
    if not text:
        return {}
    if text.startswith("["):
        rows = json.loads(text)
    else:
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    return {row["Service"]: row for row in rows}


def stack_status(states: Mapping[str, Mapping], ready: bool) -> tuple[str, str]:
    """("ready" | "waiting" | "failed", what to print). Failed: init ended with an error, or the
    api or worker container stopped (a crash: they restart unless stopped)."""
    init = states.get("init")
    if init and init.get("State") == "exited" and init.get("ExitCode") not in (0, None):
        return "failed", f"init exited with code {init.get('ExitCode')}"
    for name in ("api", "worker"):
        row = states.get(name)
        if row and row.get("State") in ("exited", "dead"):
            return "failed", f"{name} is {row.get('State')} (code {row.get('ExitCode')})"
    if ready:
        return "ready", "the API answers /readyz"
    parts = []
    for name in ("init", "api", "worker"):
        row = states.get(name)
        state = "not created" if row is None else row.get("State")
        health = (row or {}).get("Health")
        parts.append(f"{name} {state}" + (f" ({health})" if health else ""))
    return "waiting", ", ".join(parts)


def daily_room_problem(metrics_text: str, key: str, min_room_usd: float) -> str | None:
    spent = gauge(metrics_text, "fd_key_spent_today_usd", key=key)
    limit = gauge(metrics_text, "fd_key_daily_limit_usd", key=key)
    if spent is None or limit is None:
        return f"/metrics shows no daily budget for key `{key}` (is Redis up?)"
    if limit - spent < min_room_usd:
        return (
            f"key `{key}` has ${limit - spent:.4f} of its ${limit:.2f} left today (UTC), under "
            f"[run.service] min_daily_room_usd ${min_room_usd:.2f}; wait for midnight UTC or "
            f"raise [api.keys.{key}] daily_usd"
        )
    return None


# --- the metrics summary -------------------------------------------------------------------

Series = dict[tuple[str, tuple[tuple[str, str], ...]], float]


def series(text: str) -> Series:
    return {(name, tuple(sorted(labels.items()))): value for name, labels, value in samples(text)}


def delta(before: Series, after: Series, name: str, by: Iterable[str]) -> dict[tuple, float]:
    """What this run added to a counter, summed over the labels not in `by`; zeros left out."""
    by = tuple(by)
    out: dict[tuple, float] = defaultdict(float)
    for (n, labels), value in after.items():
        if n != name:
            continue
        d = dict(labels)
        out[tuple(d.get(k, "") for k in by)] += value - before.get((n, labels), 0.0)
    return {k: v for k, v in out.items() if abs(v) > 1e-12}


def one(s: Series, name: str, **labels: str) -> float | None:
    want = set(labels.items())
    values = [v for (n, ls), v in s.items() if n == name and want <= set(ls)]
    return sum(values) if values else None


def counts(d: Mapping[tuple, float], digits: int = 0) -> str:
    if not d:
        return "none"
    return ", ".join(f"{'/'.join(k)} {v:.{digits}f}" for k, v in sorted(d.items()))


def metrics_summary(before_text: str, after_text: str, key: str) -> list[str]:
    """The four signals over this run: counters as the change since the run started, gauges as
    they are at the end. From the API's /metrics; the worker counts its job questions on its own
    port, but their cost is in the shared guard total."""
    b, a = series(before_text), series(after_text)
    lines = ["traffic:"]
    lines.append(
        "  HTTP requests by route/status: "
        + counts(delta(b, a, "fd_http_requests_total", ("route", "status")))
    )
    lines.append(
        "  answers by endpoint/outcome: "
        + counts(delta(b, a, "fd_answers_total", ("endpoint", "outcome")))
    )
    lines.append("latency (mean over this run):")
    sums = delta(b, a, "fd_answer_duration_seconds_sum", ("endpoint", "cache"))
    ns = delta(b, a, "fd_answer_duration_seconds_count", ("endpoint", "cache"))
    for k in sorted(ns):
        lines.append(f"  answer {'/'.join(k)}: {sums.get(k, 0) / ns[k]:.2f} s over {ns[k]:.0f}")
    ttft_sum = delta(b, a, "fd_model_ttft_seconds_sum", ("model",))
    ttft_n = delta(b, a, "fd_model_ttft_seconds_count", ("model",))
    for k in sorted(ttft_n):
        lines.append(f"  model {k[0]} first token: {ttft_sum.get(k, 0) / ttft_n[k]:.2f} s")
    lines.append("errors:")
    lines.append(
        "  model calls by model/role/outcome: "
        + counts(delta(b, a, "fd_model_calls_total", ("model", "role", "outcome")))
    )
    lines.append(
        "  provider attempt errors: "
        + counts(delta(b, a, "fd_provider_attempt_errors_total", ("model", "status")))
    )
    lines.append("  fallbacks: " + counts(delta(b, a, "fd_fallbacks_total", ("reason",))))
    lines.append("  API errors by code: " + counts(delta(b, a, "fd_api_errors_total", ("code",))))
    lines.append(
        "  guardrail events: " + counts(delta(b, a, "fd_guardrail_events_total", ("kind",)))
    )
    lines.append("saturation (now):")
    queued, processing = one(a, "fd_jobs_queued"), one(a, "fd_jobs_processing")
    lines.append(
        f"  jobs queued {fmt(queued)}, processing {fmt(processing)}, workers alive "
        f"{fmt(one(a, 'fd_workers_alive'))}"
    )
    lines.append(
        f"  stage 4 guard ${fmt(one(a, 'fd_guard_spent_usd'), 4)} of "
        f"${fmt(one(a, 'fd_guard_limit_usd'), 2)}"
    )
    lines.append(
        f"  key {key}: ${fmt(one(a, 'fd_key_spent_today_usd', key=key), 4)} of "
        f"${fmt(one(a, 'fd_key_daily_limit_usd', key=key), 2)} today, "
        f"{fmt(one(a, 'fd_key_rate_window_requests', key=key))} of "
        f"{fmt(one(a, 'fd_key_rate_limit_per_minute', key=key))} requests this minute"
    )
    return lines


def fmt(value: float | None, digits: int = 0) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def run_cost(before_text: str, after_text: str) -> float | None:
    """This run's cost: the stage 4 guard total after minus before (the API and the worker
    share it, so the job's answers are in it)."""
    b = gauge(before_text, "fd_guard_spent_usd")
    a = gauge(after_text, "fd_guard_spent_usd")
    return None if a is None or b is None else a - b

"""Running a benchmark against the service (S4-20; moved here from scripts/bench.py in S4-22, so
`make bench` and `make run` share it).

`bench()` checks the service before the first request, with no paid call, then sends every
request (evals/bench.run_phases) and writes the run file:
- the API key: `API_KEY` in the environment, else the given key's entry of `API_KEYS` (.env);
- `GET /readyz` must be 200;
- the cold check: `/metrics` must show no model call yet (`fd_model_calls_total` all 0), so the
  first request is the API process's first. With `warm_ok`, a warm API only leaves the cold
  request out, and the run says so;
- the stage 4 guard must have room for every request at its `[agent] max_usd` limit;
- the prices of the agent model and the fallback model are read from OpenRouter's public
  `GET /api/v1/models` (no key, no cost) and saved with the date.

A run stopped with Ctrl-C is saved with `complete: false`.
"""

import json
import os
import platform
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
from prometheus_client.parser import text_string_to_metric_families

from evals.bench import (
    RESULTS_DIR,
    BenchError,
    load_bench_queries,
    load_run,
    run_path_of,
    run_phases,
    summarize,
)
from evals.gate import head_commit
from factory_docs.config import ROOT, Config, load_env
from factory_docs.openrouter import listed_models, listed_price
from factory_docs.service.auth import ApiKeyError, parse_api_keys

DEFAULT_URL = "http://127.0.0.1:8000"
DEFAULT_TARGET = "docker compose"


@dataclass(frozen=True)
class BenchOptions:
    """One benchmark: where it sends, how many requests, as which key, and where the run goes.
    key: an `[api.keys]` name. out_dir: `evals/results/bench` for `make bench` (committed, read
    by the report), `results/run/bench` for `make run` (gitignored)."""

    url: str
    runs: int
    concurrency: int
    key: str
    target: str = DEFAULT_TARGET
    warm_ok: bool = False
    out_dir: Path = RESULTS_DIR


def api_secret(config: Config, key: str) -> str:
    """The key the benchmark sends: API_KEY, else the entry `key` of API_KEYS (.env)."""
    if secret := os.environ.get("API_KEY"):
        return secret
    load_env()
    text = os.environ.get("API_KEYS")
    if not text:
        raise BenchError(f"set API_KEY, or put a `{key}` key in API_KEYS in .env (`make api-key`)")
    try:
        keys = parse_api_keys(text, config)
    except ApiKeyError as e:
        raise BenchError(str(e)) from e
    if key not in keys:
        raise BenchError(
            f"API_KEYS in .env has no `{key}` key: add one with "
            f"`make api-key NAME={key}` (and restart the service), or set API_KEY"
        )
    return keys[key]


def samples(text: str) -> list[tuple[str, dict, float]]:
    return [
        (sample.name, sample.labels, sample.value)
        for family in text_string_to_metric_families(text)
        for sample in family.samples
    ]


def model_calls_so_far(metrics_text: str) -> float:
    """The API process's model calls since it started (its counters start at 0, S4-17)."""
    return sum(v for name, _, v in samples(metrics_text) if name == "fd_model_calls_total")


def check_cold(calls_before: float, warm_ok: bool) -> bool:
    """Whether the first request is cold: the API process has made no model call yet. A warm
    API stops the run unless warm_ok (then the run has no cold request)."""
    if calls_before and not warm_ok:
        raise BenchError(
            f"the API has already made {calls_before:.0f} model calls, so the first request "
            "would not be cold: restart it (`docker compose restart api`), or pass --warm-ok "
            "(WARM_OK=1) to leave the cold request out"
        )
    return calls_before == 0


def gauge(metrics_text: str, name: str, **labels: str) -> float | None:
    return next(
        (
            v
            for n, have, v in samples(metrics_text)
            if n == name and all(have.get(k) == w for k, w in labels.items())
        ),
        None,
    )


def check_guard(metrics_text: str, requests: int, max_usd: float) -> None:
    spent = gauge(metrics_text, "fd_guard_spent_usd")
    limit = gauge(metrics_text, "fd_guard_limit_usd")
    if spent is None or limit is None:
        raise BenchError("/metrics shows no stage 4 guard total (is Redis up?)")
    worst = requests * max_usd
    if spent + worst > limit:
        raise BenchError(
            f"the stage 4 guard has ${limit - spent:.2f} left, and {requests} requests may cost "
            f"up to ${worst:.2f} ([agent] max_usd each)"
        )
    print(f"stage 4 guard: ${spent:.4f} of ${limit:.2f} spent; this run costs at most ${worst:.2f}")


def prices(config: Config) -> dict:
    """The listed price of the agent model and the fallback model, as of today (UTC)."""
    keys = [config.agent.model] + ([config.fallback.model] if config.fallback.model else [])
    listed = listed_models(config.openrouter)
    out = {}
    for key in keys:
        model = config.models[key]
        entry = listed.get(model.slug)
        if entry is None:
            raise BenchError(f"{model.slug} is not listed on OpenRouter")
        price_in, price_out = listed_price(entry)
        out[key] = {
            "slug": model.slug,
            "listed_in": price_in,
            "listed_out": price_out,
            "config_in": model.price_in_usd_per_mtok,
            "config_out": model.price_out_usd_per_mtok,
            "config_checked": model.price_checked.isoformat(),
        }
        same = (price_in, price_out) == (model.price_in_usd_per_mtok, model.price_out_usd_per_mtok)
        note = "as in config.toml" if same else "WARNING: differs from config.toml"
        print(f"price {key}: ${price_in} in / ${price_out} out per 1M tokens ({note})")
    return {"checked": datetime.now(UTC).date().isoformat(), "models": out}


def docker_cpus() -> int | None:
    """The CPUs Docker gives its containers (Docker Desktop's VM on a Mac), if Docker answers."""
    try:
        out = subprocess.run(
            ["docker", "info", "--format", "{{.NCPU}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return int(out.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def settings(config: Config, opts: BenchOptions, queries, cold: bool, calls_before: float) -> dict:
    return {
        "target": opts.target,
        "url": opts.url,
        "key": opts.key,
        "queries": [q.id for q in queries],
        "runs": opts.runs,
        "concurrency": opts.concurrency,
        "request_timeout_s": config.bench.request_timeout_s,
        "tool_timeout_s": config.tools.timeout_s,
        "cold_checked": cold,
        "model_calls_before": calls_before,
        "agent": {
            "model": config.agent.model,
            "prompt": config.agent.prompt,
            "prompt_version": config.agent.prompt_version,
            "max_steps": config.agent.max_steps,
            "max_usd": config.agent.max_usd,
            "request_timeout_s": config.agent.request_timeout_s,
        },
        "fallback_model": config.fallback.model,
        "search": {
            "embedding": config.embedding.model,
            "reranker": config.reranking.model,
            "rerank_candidates": config.reranking.candidates,
        },
        "environment": {
            "docker_ncpu": docker_cpus() if "compose" in opts.target else None,
            "client_platform": platform.platform(),
            "client_cpus": os.cpu_count(),
        },
    }


def progress(record: dict) -> None:
    client = record["client"]
    ttft = "-" if client["ttft_s"] is None else f"{client['ttft_s']:.2f}"
    cost = (record.get("answer") or {}).get("cost_usd")
    extra = f" ${cost:.5f}" if cost is not None else f" {record.get('error_code') or ''}"
    print(
        f"{record['phase']:<10} {record['run']} {record['query_id']}: {record['status']:<8} "
        f"e2e {client['e2e_s']:.2f} s, TTFT {ttft} s{extra}",
        flush=True,
    )


def write_run(run: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(run, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def shown_path(path: Path) -> str:
    """The run file as the summary names it: from the repo root when it is inside the repo."""
    try:
        return run_path_of(path)
    except ValueError:
        return str(path)


def print_summary(run: dict, path: Path) -> None:
    sm = summarize(run)
    seq, cold = sm["latency"]["sequential"], sm["latency"]["cold"]
    conc, c = sm["latency"]["concurrent"], sm["cost"]

    def sec(v):
        return "-" if v is None else f"{v:.2f} s"

    print(f"\n{shown_path(path)}")
    print(f"cold: e2e {sec(cold['e2e_p50'])}, TTFT {sec(cold['ttft_p50'])}")
    print(
        f"sequential ({seq['answered']}/{seq['requests']} answered): e2e p50 "
        f"{sec(seq['e2e_p50'])}, p99 {sec(seq['e2e_p99'])}; TTFT p50 {sec(seq['ttft_p50'])}, "
        f"p99 {sec(seq['ttft_p99'])}"
    )
    print(
        f"concurrent ({conc['answered']}/{conc['requests']} answered): e2e p50 "
        f"{sec(conc['e2e_p50'])}, p99 {sec(conc['e2e_p99'])}"
    )
    for group, row in sm["stages"]["sequential"]["groups"].items():
        print(f"  {group:<42} {sec(row['mean_s'])}")
    per_1000 = c["per_1000_usd"]
    print(
        f"cost per 1000 requests: {'-' if per_1000 is None else f'${per_1000:.2f}'}; "
        f"this run: ${c['bench_spent_usd']:.4f}"
    )


async def bench(
    config: Config, opts: BenchOptions, transport: httpx.AsyncBaseTransport | None = None
) -> Path:
    """Run one benchmark and write its run file into opts.out_dir; returns the file. transport:
    for tests (the app over ASGI)."""
    queries = load_bench_queries(ROOT / config.bench.queries)
    if opts.concurrency > len(queries):
        raise BenchError(f"--concurrency {opts.concurrency}: only {len(queries)} questions")
    secret = api_secret(config, opts.key)
    requests = 1 + opts.runs * len(queries) + opts.concurrency  # the cold one at most
    limits = httpx.Limits(max_connections=opts.concurrency + 4)
    async with httpx.AsyncClient(
        base_url=opts.url,
        headers={"X-API-Key": secret},
        timeout=30.0,
        limits=limits,
        transport=transport,
    ) as http:
        try:
            ready = await http.get("/readyz")
        except httpx.HTTPError as e:
            raise BenchError(f"no service at {opts.url} ({type(e).__name__}); start it") from e
        if ready.status_code != 200:
            raise BenchError(f"/readyz is {ready.status_code}: {ready.text}")
        metrics_text = (await http.get("/metrics")).text
        calls_before = model_calls_so_far(metrics_text)
        cold = check_cold(calls_before, opts.warm_ok)
        check_guard(metrics_text, requests, config.agent.max_usd)
        listed = prices(config)
        now = datetime.now(UTC)
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        path = opts.out_dir / f"{stamp}.json"
        run = {
            "kind": "bench_run",
            "created_at": now.isoformat(timespec="seconds"),
            "complete": False,
            "git": {"commit": head_commit()},
            "settings": settings(config, opts, queries, cold, calls_before),
            "prices": listed,
            "requests": [],
        }
        print(
            f"{requests - (0 if cold else 1)} requests to {opts.url} "
            f"({'cold first' if cold else 'warm: no cold request'}); run {stamp}"
        )
        try:
            run["requests"] = await run_phases(
                http,
                queries,
                stamp,
                opts.runs,
                opts.concurrency,
                config.bench.request_timeout_s,
                config.bench.trace_wait_s,
                cold=cold,
                report=lambda r: (run["requests"].append(r), progress(r)),
            )
            run["complete"] = True
        finally:
            write_run(run, path)
    return path


def latest_complete(results_dir: Path = RESULTS_DIR) -> Path:
    complete = [p for p in sorted(results_dir.glob("*.json")) if load_run(p).get("complete")]
    if not complete:
        raise BenchError("no complete benchmark run in evals/results/bench; run `make bench`")
    return complete[-1]

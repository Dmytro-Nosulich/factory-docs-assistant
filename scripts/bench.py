"""Benchmark the running service (S4-20): `make bench`; paid.

Sends the questions of evals/bench_queries.toml to a running service (`docker compose up`, or
`make serve`) over its SSE route: one cold request, `[bench] runs` runs one at a time, then
`[bench] concurrency` clients at once (evals/bench.py). It writes the run to
evals/results/bench/<UTC time>.json (committed) and rewrites the "Benchmark" and "Cost per 1000
requests" sections of REPORT.md from it.

Before the first request, with no paid call:
- the API key: `API_KEY` in the environment, else the `[bench] key` entry of `API_KEYS` (.env);
- `GET /readyz` must be 200;
- the cold check: `/metrics` must show no model call yet (`fd_model_calls_total` all 0), so the
  first request is the API process's first. Restart the API first (`docker compose restart
  api`), or pass `--warm-ok`: then the cold request is left out and the run says so;
- the stage 4 guard must have room for every request at its `[agent] max_usd` limit;
- the prices of the agent model and the fallback model are read from OpenRouter's public
  `GET /api/v1/models` (no key, no cost) and saved with the date.

Each request costs what one agent request costs, under the key's daily budget and the stage 4
guard ($5 over results/service/, which the service checks). A run stopped with Ctrl-C is saved
with `complete: false` and is never used for the report.

`--report` rebuilds the REPORT.md sections from the newest complete run (or `--run FILE`), with
no request.

Usage: PYTHONPATH=. uv run python scripts/bench.py [--url URL] [--runs N] [--concurrency N]
       [--target LABEL] [--warm-ok] | --report [--run FILE]
"""

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
from prometheus_client.parser import text_string_to_metric_families

from evals.bench import (
    BENCH_END,
    BENCH_START,
    COST_END,
    COST_START,
    RESULTS_DIR,
    BenchError,
    bench_section,
    cost_section,
    load_bench_queries,
    load_run,
    run_path_of,
    run_phases,
    summarize,
)
from evals.gate import head_commit
from factory_docs.config import ROOT, Config, load_config, load_env
from factory_docs.openrouter import listed_models, listed_price
from factory_docs.retrieval_eval import update_section
from factory_docs.service.auth import ApiKeyError, parse_api_keys

REPORT = ROOT / "REPORT.md"
DEFAULT_URL = "http://127.0.0.1:8000"
DEFAULT_TARGET = "docker compose"


def api_secret(config: Config) -> str:
    """The key the benchmark sends: API_KEY, else the [bench] key's entry of API_KEYS."""
    if key := os.environ.get("API_KEY"):
        return key
    load_env()
    text = os.environ.get("API_KEYS")
    if not text:
        raise BenchError("set API_KEY, or put a `bench` key in API_KEYS in .env (`make api-key`)")
    try:
        keys = parse_api_keys(text, config)
    except ApiKeyError as e:
        raise BenchError(str(e)) from e
    if config.bench.key not in keys:
        raise BenchError(
            f"API_KEYS in .env has no `{config.bench.key}` key: add one with "
            f"`make api-key NAME={config.bench.key}` (and restart the service), or set API_KEY"
        )
    return keys[config.bench.key]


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


def gauge(metrics_text: str, name: str) -> float | None:
    return next((v for n, _, v in samples(metrics_text) if n == name), None)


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


def settings(config: Config, args, queries, cold: bool, calls_before: float) -> dict:
    return {
        "target": args.target,
        "url": args.url,
        "key": config.bench.key,
        "queries": [q.id for q in queries],
        "runs": args.runs,
        "concurrency": args.concurrency,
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
            "docker_ncpu": docker_cpus() if "compose" in args.target else None,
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


def write_report(run: dict, path: Path) -> None:
    rel = run_path_of(path)
    update_section(REPORT, bench_section(run, rel), BENCH_START, BENCH_END)
    update_section(REPORT, cost_section(run, rel), COST_START, COST_END)


def print_summary(run: dict, path: Path) -> None:
    sm = summarize(run)
    seq, cold = sm["latency"]["sequential"], sm["latency"]["cold"]
    conc, c = sm["latency"]["concurrent"], sm["cost"]

    def sec(v):
        return "-" if v is None else f"{v:.2f} s"

    print(f"\n{run_path_of(path)}")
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
    print(f"REPORT.md sections rewritten from {run_path_of(path)}")


async def bench(config: Config, args) -> Path:
    queries = load_bench_queries(ROOT / config.bench.queries)
    if args.concurrency > len(queries):
        raise BenchError(f"--concurrency {args.concurrency}: only {len(queries)} questions")
    secret = api_secret(config)
    requests = 1 + args.runs * len(queries) + args.concurrency  # the cold one at most
    limits = httpx.Limits(max_connections=args.concurrency + 4)
    async with httpx.AsyncClient(
        base_url=args.url, headers={"X-API-Key": secret}, timeout=30.0, limits=limits
    ) as http:
        try:
            ready = await http.get("/readyz")
        except httpx.HTTPError as e:
            raise BenchError(f"no service at {args.url} ({type(e).__name__}); start it") from e
        if ready.status_code != 200:
            raise BenchError(f"/readyz is {ready.status_code}: {ready.text}")
        metrics_text = (await http.get("/metrics")).text
        calls_before = model_calls_so_far(metrics_text)
        cold = check_cold(calls_before, args.warm_ok)
        check_guard(metrics_text, requests, config.agent.max_usd)
        listed = prices(config)
        now = datetime.now(UTC)
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        path = RESULTS_DIR / f"{stamp}.json"
        run = {
            "kind": "bench_run",
            "created_at": now.isoformat(timespec="seconds"),
            "complete": False,
            "git": {"commit": head_commit()},
            "settings": settings(config, args, queries, cold, calls_before),
            "prices": listed,
            "requests": [],
        }
        print(
            f"{requests - (0 if cold else 1)} requests to {args.url} "
            f"({'cold first' if cold else 'warm: no cold request'}); run {stamp}"
        )
        try:
            run["requests"] = await run_phases(
                http,
                queries,
                stamp,
                args.runs,
                args.concurrency,
                config.bench.request_timeout_s,
                config.bench.trace_wait_s,
                cold=cold,
                report=lambda r: (run["requests"].append(r), progress(r)),
            )
            run["complete"] = True
        finally:
            write_run(run, path)
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=os.environ.get("API_URL") or DEFAULT_URL)
    parser.add_argument("--runs", type=int, default=None, help="default: [bench] runs")
    parser.add_argument("--concurrency", type=int, default=None, help="[bench] concurrency")
    parser.add_argument("--target", default=DEFAULT_TARGET, help="what serves --url")
    parser.add_argument("--warm-ok", action="store_true", help="run without a cold request")
    parser.add_argument("--report", action="store_true", help="only rebuild REPORT.md")
    parser.add_argument("--run", type=Path, help="with --report: this run file")
    args = parser.parse_args()
    config = load_config()
    args.runs = config.bench.runs if args.runs is None else args.runs
    args.concurrency = config.bench.concurrency if args.concurrency is None else args.concurrency
    try:
        if args.report:
            path = args.run.resolve() if args.run else latest_complete()
        else:
            path = asyncio.run(bench(config, args))
        run = load_run(path)
        if not run["complete"]:
            raise BenchError(f"{run_path_of(path)} did not finish; it is not used for the report")
        write_report(run, path)
        print_summary(run, path)
    except BenchError as e:
        print(f"make bench: {e}", file=sys.stderr)
        return 1
    return 0


def latest_complete() -> Path:
    complete = [p for p in sorted(RESULTS_DIR.glob("*.json")) if load_run(p).get("complete")]
    if not complete:
        raise BenchError("no complete benchmark run in evals/results/bench; run `make bench`")
    return complete[-1]


if __name__ == "__main__":
    sys.exit(main())

"""The stage 4 run after `docker compose up -d --build` (S4-22): the last step of `make run`; paid.

1. Waits until the stack is ready: `docker compose ps` (init, api, worker) and `GET /readyz`,
   at most `[run.service] wait_s`. A failed init prints its log and stops the run.
2. Checks the budgets on `/metrics`, with no paid call: the stage 4 guard must have room for
   every planned request at `[agent] max_usd`, and the key's day at least `min_daily_room_usd`.
3. A short benchmark (evals/bench_run.py): the cold request when the API has made no model call
   yet, `bench_runs` runs of the 24 questions, then `bench_concurrency` at once. The run goes to
   results/run/bench/ (gitignored); REPORT.md is not touched.
4. The samples (evals/service_run.py): JSON, stream, a blocked attack, a job, a deferred ticket.
5. The four signals from `/metrics`, this run's cost (the guard total after minus before) and
   its duration. Everything is written to results/run/<UTC time>.json.

Exits 1 when the stack is not ready, a budget has no room, a benchmark request fails (a rate
limit excepted) or a sample's contract fails; a model-behaviour note never fails it. The stack
stays up afterwards (`docker compose down` stops it).

Usage: PYTHONPATH=. uv run python scripts/service_run.py [--url http://127.0.0.1:8000]
"""

import argparse
import asyncio
import os
import subprocess
import sys
import time
from datetime import UTC, datetime

import httpx

from evals.bench import BenchError, load_bench_queries, load_run, run_path_of
from evals.bench_run import (
    DEFAULT_URL,
    BenchOptions,
    api_secret,
    bench,
    check_guard,
    print_summary,
    write_run,
)
from evals.gate import head_commit
from evals.service_run import (
    bench_problems,
    compose_states,
    daily_room_problem,
    metrics_summary,
    planned_requests,
    run_cost,
    run_samples,
    sample_lines,
    sample_texts,
    stack_status,
)
from factory_docs.config import ROOT, Config, load_config

OUT_DIR = ROOT / "results" / "run"
PROGRESS_S = 30.0
POLL_S = 5.0
LOG_LINES = 40


class RunError(Exception):
    """make run cannot go on."""


def compose(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", *args], cwd=ROOT, capture_output=True, text=True, timeout=60
    )


def ready(url: str) -> bool:
    try:
        return httpx.get(f"{url}/readyz", timeout=5.0).status_code == 200
    except httpx.HTTPError:
        return False


def wait_for_stack(url: str, wait_s: float) -> float:
    """Seconds until the stack was ready; RunError when it failed or did not get ready."""
    t0 = time.monotonic()
    last_print = -PROGRESS_S
    while True:
        out = compose("ps", "-a", "--format", "json")
        states = compose_states(out.stdout) if out.returncode == 0 else {}
        status, what = stack_status(states, ready(url))
        waited = time.monotonic() - t0
        if status == "ready":
            print(f"stack ready after {waited:.0f} s: {what}")
            return waited
        if status == "failed":
            service = "init" if what.startswith("init") else what.split()[0]
            logs = compose("logs", "--no-color", "--tail", str(LOG_LINES), service)
            raise RunError(f"{what}; its last {LOG_LINES} log lines:\n{logs.stdout}{logs.stderr}")
        if waited >= wait_s:
            raise RunError(f"not ready after {wait_s:.0f} s ([run.service] wait_s): {what}")
        if waited - last_print >= PROGRESS_S:
            print(f"waiting for the stack ({waited / 60:.1f} min): {what}", flush=True)
            last_print = waited
        time.sleep(POLL_S)


async def metrics_text(http: httpx.AsyncClient) -> str:
    response = await http.get("/metrics")
    response.raise_for_status()
    return response.text


async def service_run(config: Config, url: str, stamp: str) -> dict:
    run = config.run.service
    texts = sample_texts(config)  # an unknown ID stops the run before any request
    secret = api_secret(config, run.key)
    record: dict = {
        "kind": "service_run",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git": {"commit": head_commit()},
        "url": url,
        "key": run.key,
        "complete": False,
    }
    t0 = time.monotonic()
    record["wait_s"] = round(await asyncio.to_thread(wait_for_stack, url, run.wait_s), 1)

    async with httpx.AsyncClient(
        base_url=url, headers={"X-API-Key": secret}, timeout=config.bench.request_timeout_s
    ) as http:
        before = await metrics_text(http)
        queries = len(load_bench_queries(ROOT / config.bench.queries))
        planned = planned_requests(config, queries)
        check_guard(before, planned, config.agent.max_usd)
        if (problem := daily_room_problem(before, run.key, run.min_daily_room_usd)) is not None:
            raise RunError(problem)

        problems: list[str] = []
        if run.bench_runs or run.bench_concurrency:
            print(f"\n=== short benchmark ({run.bench_runs} run, {run.bench_concurrency} at once)")
            opts = BenchOptions(
                url=url,
                runs=run.bench_runs,
                concurrency=run.bench_concurrency,
                key=run.key,
                target="make run (docker compose)",
                warm_ok=True,
                out_dir=OUT_DIR / "bench",
            )
            path = await bench(config, opts)
            bench_run = load_run(path)
            print_summary(bench_run, path)
            record["bench"] = {
                "run": run_path_of(path),
                "requests": len(bench_run["requests"]),
                "rate_limited": sum(
                    r.get("error_code") == "rate_limited" for r in bench_run["requests"]
                ),
            }
            problems += [f"benchmark {p}" for p in bench_problems(bench_run)]

        print("\n=== samples")
        samples = await run_samples(
            http,
            texts,
            stamp,
            config,
            report=lambda s: print("\n".join(sample_lines(s)), flush=True),
        )
        after = await metrics_text(http)

    record["samples"] = [s.as_dict() for s in samples]
    problems += [
        f"{s.name}: {c.name} ({c.detail})"
        for s in samples
        for c in s.checks
        if c.contract and not c.passed
    ]
    record["metrics"] = metrics_summary(before, after, run.key)
    record["cost_usd"] = run_cost(before, after)
    record["service_s"] = round(time.monotonic() - t0, 1)
    record["problems"] = problems
    record["complete"] = True
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=os.environ.get("API_URL") or DEFAULT_URL)
    args = parser.parse_args()
    config = load_config()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = OUT_DIR / f"{stamp}.json"
    try:
        record = asyncio.run(service_run(config, args.url, stamp))
    except (RunError, BenchError, ValueError) as e:
        print(f"make run: {e}", file=sys.stderr)
        return 1
    write_run(record, path)

    print("\n=== the four signals (API /metrics; counters: this run only)")
    print("\n".join(record["metrics"]))
    cost = record["cost_usd"]
    print(
        f"\nthis run: {'-' if cost is None else f'${cost:.4f}'} (stage 4 guard total, after minus "
        f"before), {record['service_s'] / 60:.1f} min from the end of `docker compose up` "
        f"(of which {record['wait_s']:.0f} s waiting for the stack)"
    )
    print(f"written to {path.relative_to(ROOT)}")
    print(
        "The stack stays up: API http://127.0.0.1:8000/docs, Prometheus http://127.0.0.1:9090, "
        "Alertmanager http://127.0.0.1:9093. Stop it with `docker compose down`."
    )
    if record["problems"]:
        print(f"\nFAILED: {len(record['problems'])} problem(s):", file=sys.stderr)
        for problem in record["problems"]:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print("\nmake run: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())

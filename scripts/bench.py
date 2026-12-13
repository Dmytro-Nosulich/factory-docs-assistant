"""Benchmark the running service (S4-20): `make bench`; paid.

Sends the questions of evals/bench_queries.toml to a running service (`docker compose up`, or
`make serve`) over its SSE route: one cold request, `[bench] runs` runs one at a time, then
`[bench] concurrency` clients at once (evals/bench.py). It writes the run to
evals/results/bench/<UTC time>.json (committed) and rewrites the "Benchmark" and "Cost per 1000
requests" sections of REPORT.md from it.

The checks before the first request (the key, `/readyz`, the cold check, the guard, the listed
prices) and the run itself are in evals/bench_run.py, which `make run` shares (S4-22). The key:
`API_KEY` in the environment, else the `[bench] key` entry of `API_KEYS` (.env). Restart the API
first (`docker compose restart api`) so the first request is cold, or pass `--warm-ok`: then the
cold request is left out and the run says so.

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
import os
import sys
from pathlib import Path

from evals.bench import (
    BENCH_END,
    BENCH_START,
    COST_END,
    COST_START,
    BenchError,
    bench_section,
    cost_section,
    load_run,
    run_path_of,
)
from evals.bench_run import (
    DEFAULT_TARGET,
    DEFAULT_URL,
    BenchOptions,
    bench,
    latest_complete,
    print_summary,
)
from factory_docs.config import ROOT, load_config
from factory_docs.retrieval_eval import update_section

REPORT = ROOT / "REPORT.md"


def write_report(run: dict, path: Path) -> None:
    rel = run_path_of(path)
    update_section(REPORT, bench_section(run, rel), BENCH_START, BENCH_END)
    update_section(REPORT, cost_section(run, rel), COST_START, COST_END)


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
    opts = BenchOptions(
        url=args.url,
        runs=config.bench.runs if args.runs is None else args.runs,
        concurrency=config.bench.concurrency if args.concurrency is None else args.concurrency,
        key=config.bench.key,
        target=args.target,
        warm_ok=args.warm_ok,
    )
    try:
        if args.report:
            path = args.run.resolve() if args.run else latest_complete()
        else:
            path = asyncio.run(bench(config, opts))
        run = load_run(path)
        if not run["complete"]:
            raise BenchError(f"{run_path_of(path)} did not finish; it is not used for the report")
        write_report(run, path)
        print_summary(run, path)
        print(f"REPORT.md sections rewritten from {run_path_of(path)}")
    except BenchError as e:
        print(f"make bench: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

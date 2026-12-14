"""The benefit comparison (S5-02): `make benefit-run` (paid) and `make benefit` (free).

`--run` sends the 10 questions of evals/benefit_set.toml to the running service (`docker compose
up`), `[benefit] runs` times one at a time, and writes evals/results/benefit/<UTC time>.json
(committed). Each request costs what one agent request costs, under the key's daily budget and
the stage 4 guard. The key: `API_KEY` in the environment, else the `--key` entry (default: the
`[bench] key`) of `API_KEYS` (.env).

Without `--run`, it scores the person's answers (evals/manual_baseline.toml) and the newest
complete run (or `--run-file FILE`) with the same rules, prints the summary and rewrites the
"Benefit" section of REPORT.md. No request is sent.

Usage: PYTHONPATH=. uv run python scripts/benefit.py [--run [--url URL] [--runs N] [--key K]]
       [--run-file FILE]
"""

import argparse
import asyncio
import sys
from pathlib import Path

from evals.bench import run_path_of
from evals.bench_run import DEFAULT_URL, BenchError
from evals.benefit import (
    END,
    START,
    RunOptions,
    benefit_run,
    latest_complete,
    load_run,
    section,
    summarize,
)
from factory_docs.benefit import load_benefit_set, load_manual
from factory_docs.config import ROOT, load_config
from factory_docs.retrieval_eval import update_section

REPORT = ROOT / "REPORT.md"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--run", action="store_true", help="send the questions (paid)")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--runs", type=int)
    parser.add_argument("--key", help="the [api.keys] name to send as (default: [bench] key)")
    parser.add_argument("--run-file", type=Path, help="score this run instead of the newest")
    args = parser.parse_args()

    config = load_config()
    b = config.benefit
    questions = load_benefit_set(ROOT / b.questions)
    try:
        if args.run:
            key = args.key or config.bench.key
            opts = RunOptions(url=args.url, key=key, runs=args.runs or b.runs)
            path = asyncio.run(benefit_run(config, questions, opts))
        else:
            path = args.run_file or latest_complete()
        run = load_run(path)
    except BenchError as e:
        print(f"benefit: {e}")
        sys.exit(1)
    if not run.get("complete"):
        print(f"benefit: {path} is not complete; no report")
        sys.exit(1)

    manual = load_manual(ROOT / b.manual, questions, b.max_seconds)
    untimed = [a.id for a in manual.answer if not a.timed]
    if untimed:
        print(f"benefit: not timed yet in {b.manual}: {', '.join(untimed)}; no report")
        sys.exit(1)
    sm = summarize(questions, manual, run, b)
    rel = run_path_of(path)
    update_section(REPORT, section(sm, run, rel, manual, b), START, END)
    h, s = sm["human"], sm["service"]
    print(f"\n{rel}")
    print(
        f"person: {h['correct']}/{sm['questions']} correct with a source, median "
        f"{h['seconds_p50'] / 60:.1f} min, mean cost ${h['cost_mean_usd']:.2f}"
    )
    print(
        f"service: {s['correct']}/{s['requests']} correct with a source, e2e p50 "
        f"{s['e2e_p50_s']:.1f} s, mean cost ${s['cost_mean_usd']:.4f}"
    )
    for row in sm["rows"]:
        misses = [
            f"run {i}: facts {sc['facts']} cited {sc['cited']} verified {sc['verified']}"
            for i, sc in enumerate(row["service"], 1)
            if not sc["correct"]
        ]
        human = "" if row["human_correct"] else f" person: facts {row['human']['facts']}"
        if misses or human:
            print(f"  {row['id']}:{human} " + "; ".join(misses))
    print("REPORT.md: Benefit section rewritten")


if __name__ == "__main__":
    main()

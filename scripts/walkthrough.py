"""One request through every layer (S5-05): `make walkthrough`; paid, about $0.01.

Needs the compose stack up (`docker compose up -d` or `make run`) and the `[walkthrough] key` in
API_KEYS (.env). In order:
1. /readyz, the stage 4 guard and the key's day must have room.
2. The `[walkthrough] question` of the benefit set plus `pii_suffix` (a made-up email) to the
   stream route, with no session. It must be a cache miss, or the run stops.
3. The same question again: a cache hit.
4. The `[walkthrough] job` test-set questions as one background job.
5. A throwaway second API container, `docker compose run` on `fallback_port` with
   MODEL_FAULTS=`fallback_faults` (the same image, Redis and Qdrant; .env unchanged), answers
   `fallback_question` on `/v1/ask`; it is removed afterwards, whatever happens.
After each request: its saved trace (GET /v1/traces/{id}) and the /metrics series it changed.
The cost is the stage 4 guard total after minus before (the API, the worker and the second
container share it in Redis).

Writes `[walkthrough] out_dir`/<UTC time>/run.json and one <trace id>.json per request, so
`make trace-spans TRACE=<that file>` prints a waterfall. Refuses to write a record whose traces
or replies hold the raw email. The README section "One request through every layer" quotes the
record.

Usage: PYTHONPATH=. uv run python scripts/walkthrough.py [--url http://127.0.0.1:8000]
"""

import argparse
import asyncio
import subprocess
import sys
import time
from datetime import UTC, datetime

import httpx

from evals.bench import fetch_trace
from evals.bench_run import DEFAULT_URL, BenchError, api_secret, check_guard
from evals.gate import head_commit
from evals.service_run import Question, daily_room_problem, job_sample, run_cost
from evals.walkthrough import (
    ask_json,
    dumps,
    layer_steps,
    miss_first_problem,
    moved,
    moved_lines,
    pii_leaks,
    steps_table,
    stream_ask,
)
from factory_docs.benefit import load_benefit_set
from factory_docs.config import ROOT, Config, load_config
from factory_docs.pii import EMAIL
from factory_docs.test_set import load_test_set
from factory_docs.tracing import waterfall

CONTAINER = "fd-walkthrough-fallback"
POLL_S = 2.0


class WalkError(Exception):
    """The walkthrough cannot go on."""


async def metrics(http: httpx.AsyncClient) -> str:
    response = await http.get("/metrics")
    response.raise_for_status()
    return response.text


async def trace_of(http: httpx.AsyncClient, trace_id: str | None, wait_s: float) -> dict:
    trace = await fetch_trace(http, trace_id, wait_s) if trace_id else None
    if not trace or "spans" not in trace:
        raise WalkError(f"no saved trace with spans for {trace_id}")
    return trace


def docker(*args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout
    )


def start_fallback_api(port: int, faults: str) -> None:
    docker("rm", "-f", CONTAINER)  # a leftover of an interrupted run
    out = docker(
        "compose", "run", "--rm", "-d", "--no-deps", "--name", CONTAINER,
        "-e", f"MODEL_FAULTS={faults}", "-p", f"127.0.0.1:{port}:8000", "api",
    )  # fmt: skip
    if out.returncode != 0:
        raise WalkError(f"cannot start the second API container: {out.stderr.strip()}")


def stop_fallback_api() -> None:
    out = docker("rm", "-f", CONTAINER)
    if out.returncode != 0:
        print(f"WARNING: could not remove {CONTAINER}: {out.stderr.strip()}", file=sys.stderr)


async def wait_ready(url: str, wait_s: float) -> float:
    t0 = time.monotonic()
    async with httpx.AsyncClient(base_url=url, timeout=5.0) as http:
        while time.monotonic() - t0 < wait_s:
            try:
                if (await http.get("/readyz")).status_code == 200:
                    return time.monotonic() - t0
            except httpx.HTTPError:
                pass
            await asyncio.sleep(POLL_S)
    raise WalkError(f"{url} was not ready after {wait_s:.0f} s ([walkthrough] ready_wait_s)")


def section(title: str) -> None:
    print(f"\n== {title}", flush=True)


async def walkthrough(config: Config, url: str, secret: str, texts: dict) -> dict:
    walk = config.walkthrough
    timeout = config.bench.request_timeout_s
    headers = {"X-API-Key": secret}
    record: dict = {
        "kind": "walkthrough",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git": {"commit": head_commit()},
        "url": url,
        "key": walk.key,
        "config": walk.model_dump(),
    }
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=timeout) as http:
        if (await http.get("/readyz")).status_code != 200:
            raise WalkError(f"{url}/readyz is not 200: start the stack (`docker compose up -d`)")
        m0 = await metrics(http)
        try:
            check_guard(m0, 3 + len(texts["job"]), config.agent.max_usd)
        except BenchError as e:
            raise WalkError(str(e)) from e
        if problem := daily_room_problem(m0, walk.key, config.run.service.min_daily_room_usd):
            raise WalkError(problem)

        section("1. one request, stream route, no session")
        main = await stream_ask(http, texts["question"], timeout)
        if problem := miss_first_problem(main):
            raise WalkError(problem)
        main_trace = await trace_of(http, main["trace_id"], walk.trace_wait_s)
        m1 = await metrics(http)
        main["metrics_moved"] = moved(m0, m1)
        record["main"] = main
        print("\n".join(steps_table(layer_steps(main_trace))))
        print("\n".join(waterfall(main_trace)))
        print("\n".join(moved_lines(main["metrics_moved"])))

        section("2. the same request again")
        hit = await stream_ask(http, texts["question"], timeout)
        hit_trace = await trace_of(http, hit["trace_id"], walk.trace_wait_s)
        m2 = await metrics(http)
        hit["metrics_moved"] = moved(m1, m2)
        record["hit"] = hit
        print(f"X-Cache {hit['x_cache']}, events {hit['events']}, {hit['client']['e2e_s']} s")
        if hit["x_cache"] != "hit":
            print(f"NOTE: the repeat was not a cache hit (X-Cache {hit['x_cache']})")

        section("3. a background job")
        sample = await job_sample(http, texts["job"], walk.job_wait_s, asyncio.sleep)
        print("\n".join(sample.lines))
        job_traces = [await trace_of(http, t, walk.trace_wait_s) for t in sample.trace_ids if t]
        m3 = await metrics(http)
        record["job"] = {
            "questions": [{"id": q.id, "text": q.text} for q in texts["job"]],
            "checks": [c.__dict__ for c in sample.checks],
            "lines": sample.lines,
            "cost_usd": sample.cost_usd,
            "trace_ids": [t["trace_id"] for t in job_traces],
            "metrics_moved": moved(m2, m3),
        }

        section("4. the fallback: a second API whose main model fails")
        port = walk.fallback_port
        start_fallback_api(port, walk.fallback_faults)
        try:
            second = f"http://127.0.0.1:{port}"
            waited = await wait_ready(second, walk.ready_wait_s)
            print(f"second API ready after {waited:.0f} s, MODEL_FAULTS={walk.fallback_faults}")
            async with httpx.AsyncClient(base_url=second, headers=headers) as http2:
                f0 = await metrics(http2)
                fallback = await ask_json(http2, texts["fallback"], timeout)
                fallback_trace = await trace_of(http2, fallback["trace_id"], walk.trace_wait_s)
                f1 = await metrics(http2)
        finally:
            stop_fallback_api()
        fallback["metrics_moved"] = moved(f0, f1)
        fallback["container"] = {"port": port, "model_faults": walk.fallback_faults}
        record["fallback"] = fallback
        body = fallback["body"]
        print(
            f"{fallback['http_status']} in {fallback['client']['e2e_s']} s, fallback "
            f"{body.get('fallback')}, X-Cache {fallback['x_cache']}, ${body.get('cost_usd')}"
        )
        print("\n".join(waterfall(fallback_trace)))

        m4 = await metrics(http)
    record["cost_usd"] = run_cost(m0, m4)
    record["traces"] = {
        t["trace_id"]: t for t in [main_trace, hit_trace, *job_traces, fallback_trace]
    }
    record["complete"] = True
    return record


def write(record: dict, raw: list[str], out_root) -> str:
    """The run file and one file per trace; refuses a record that holds the raw values."""
    traces = record.pop("traces")
    replies = [record["main"]["done"], record["hit"]["done"], record["fallback"]["body"]]
    leaks = [p for value in raw for p in pii_leaks([traces, replies], value)]
    if leaks:
        raise WalkError(f"the raw personal data is in {leaks[:5]}: nothing written")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = out_root / stamp
    out.mkdir(parents=True, exist_ok=False)
    record["trace_files"] = sorted(f"{t}.json" for t in traces)
    (out / "run.json").write_text(dumps(record), encoding="utf-8")
    for trace_id, trace in traces.items():
        (out / f"{trace_id}.json").write_text(dumps(trace), encoding="utf-8")
    return str(out.relative_to(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=DEFAULT_URL)
    args = parser.parse_args()
    config = load_config()
    walk = config.walkthrough
    benefit = {q.id: q for q in load_benefit_set()}
    tests = {q.id: q for q in load_test_set()}
    unknown = [i for i in (walk.question, walk.fallback_question) if i not in benefit]
    unknown += [i for i in walk.job if i not in tests]
    if unknown:
        print(f"walkthrough: unknown question IDs {unknown}", file=sys.stderr)
        return 1
    question = benefit[walk.question].question + walk.pii_suffix
    raw = EMAIL.findall(walk.pii_suffix)
    if not raw:
        print("walkthrough: [walkthrough] pii_suffix holds no email to mask", file=sys.stderr)
        return 1
    texts = {
        "question": question,
        "fallback": benefit[walk.fallback_question].question,
        "job": [
            Question(i, tests[i].question, tests[i].language, tests[i].category.value)
            for i in walk.job
        ],
    }
    try:
        secret = api_secret(config, walk.key)
        record = asyncio.run(walkthrough(config, args.url, secret, texts))
        folder = write(record, raw, ROOT / walk.out_dir)
    except (WalkError, BenchError) as e:
        print(f"walkthrough: {e}", file=sys.stderr)
        return 1
    cost = record["cost_usd"]
    print(f"\nwrote {folder}/ (run.json and {len(record['trace_files'])} traces)")
    print(f"cost: ${cost:.5f} (the stage 4 guard, after minus before)" if cost is not None else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# Report: industrial documentation assistant (course project)

The assistant answers questions about safety data sheets, specifications and regulations in several languages. Every claim in an answer carries a quote from a document, and when the documents do not answer, it says so. It is built for the EHS (environment, health and safety) specialist at a mid-size plant in Ukraine or the EU, which buys chemicals from suppliers in several countries, and for the plant's shift staff ([README, "The problem and the user"](README.md#the-problem-and-the-user)).

This is the report on the final version, the system as it is handed in. It was built in four stages, and each stage has its own report and git tag (below). Here the whole system is measured as one service: an agent with tools over cited search, behind an HTTP API. The API has:
- a JSON route and an SSE stream;
- a Redis cache, with request limits and a daily budget per API key;
- background jobs;
- input, document and output guardrails, and PII masking;
- traces, metrics and an alert;
- a fallback model.

**Where the course page's items are.** In this report:
- the benefit against a person: [Benefit: the assistant against a person](#benefit-the-assistant-against-a-person);
- evals on the final version: [Evals on the final version](#evals-on-the-final-version);
- the benchmark and the cost: [Benchmark](#benchmark), [Cost per 1000 requests](#cost-per-1000-requests) and [Optimization: before and after](#optimization-before-and-after);
- the guardrail checks: [Guardrail checks](#guardrail-checks) and [Fallback and alert](#fallback-and-alert);
- the failure analysis: [Failure analysis](#failure-analysis) and [Limits of these numbers](#limits-of-these-numbers).

In the README:
- the problem and the user: [The problem and the user](README.md#the-problem-and-the-user);
- why AI, and not a simpler tool: [Why AI: the evidence](README.md#why-ai-the-evidence);
- the architecture: [Architecture: the layers](README.md#architecture-the-layers);
- the production features on one live request: [One request through every layer](README.md#one-request-through-every-layer);
- how to run it: [Quick start](README.md#quick-start);
- the limits of every stage: [Known limits (all stages)](README.md#known-limits-all-stages).

Every number comes from a script in this repo, and each section names its command. Four sections are generated, and their markers say so. `tests/test_stage4_report.py` checks every hand-written number against the committed files.

Setup:
- the service runs under `docker compose` on an Apple M4 Pro, with 14 CPUs in the Docker VM;
- the query embedding and the reranker run on the CPU, inside the API process;
- the agent model is Haiku 5.5 through OpenRouter, with prompt agent v6. The fallback model is gpt-6-luna;
- the benchmark, the evals and the alert drill ran on 2026-12-13, and the fallback quality run on 2026-12-12;
- the benefit run ran on 2026-12-14, at commit 685288c.

Earlier stages:
- [Stage 1 report](docs/reports/stage-1.md): structured extraction, cloud vs local model. Submitted state: tag [`stage-1-submitted`](https://github.com/Dmytro-Nosulich/factory-docs-assistant/tree/stage-1-submitted).
- [Stage 2 report](docs/reports/stage-2.md): RAG with citations, and evals in CI. Submitted state: tag [`stage-2-submitted`](https://github.com/Dmytro-Nosulich/factory-docs-assistant/tree/stage-2-submitted).
- [Stage 3 report](docs/reports/stage-3.md): an agent with tools, MCP, memory and feedback. Submitted state: tag [`stage-3-submitted`](https://github.com/Dmytro-Nosulich/factory-docs-assistant/tree/stage-3-submitted).
- Stage 4, the production service: this file as submitted is tag [`stage-4-submitted`](https://github.com/Dmytro-Nosulich/factory-docs-assistant/tree/stage-4-submitted).
- The course project: this report and the repository as handed in are tag [`course-project-submitted`](https://github.com/Dmytro-Nosulich/factory-docs-assistant/tree/course-project-submitted).

## Results at a glance
- **Benefit.** 10 questions plant staff would ask, answered by hand and by the service ([Benefit](#benefit-the-assistant-against-a-person)):
  - the person: 8/10 correct with a source, a median of 5.0 min and $3.21 per answer;
  - the service: 27/30 answers correct with a source, a median of 8.8 s and $0.0032 per answer.

  n is 10 questions and one person, so these numbers are rough.
- **Latency.** The benchmark sends the 24 test-set questions in 3 runs, one request at a time. Each request is a new session, so the cache is never used.
  - End to end: p50 9.51 s, p99 25.38 s.
  - The first streamed text comes at p50 1.16 s. The first token of the answer itself comes at p50 8.28 s.
  - The reranker takes 58.6 % of the time, and the model 34.9 %.
- **Cost.** $3.00 per 1000 requests that the agent answers. That is the model calls only: the embedding and the rerank run locally. A cache hit costs $0.
- **Optimization.** The reranker now rescores 15 candidates instead of 30.
  - The mean end-to-end time went down by 39.1 %, from 16.43 s to 10.01 s.
  - The stage 2 and stage 3 gates stayed green at the same thresholds.
- **Under load it does not hold.** With 20 clients at once, the e2e p50 was 95.13 s. 18 of the 20 requests that searched got no search result, because every search waits for the one shared retriever.
- **Guardrails.** A free eval of 69 cases:
  - attacks on the input were blocked 22/22, or 22/26 with 4 known misses;
  - normal and near-miss requests passed 21/21;
  - of 4223 chunks, only the 2 of D078 are flagged. D078 is the synthetic test document.
- **Final evals.** Stage 2: MRR@10 0.628, test set passed 18/24. Stage 3: tasks passed 76/90, with 0 actions without permission.
- **Fallback and alert.**
  - gpt-6-luna passed 22/30 stage 3 tasks, with 0 actions without permission.
  - In a drill with the main model failing, the alert fired, and it resolved after the fault was removed.
- **Found and fixed.** 1 of the 93 requests of the final benchmark failed with `internal_error`. The cause was a TLS error that our client did not treat as a network error. It is fixed since S4-26 ([failure 1](#1-t16-a-tls-error-is-not-treated-as-a-network-error)).

## Evals on the final version
The stage 2 and stage 3 evals ran on 2026-12-13, after the S4-21 change. They are the "After" column of the gate table in [Optimization: before and after](#optimization-before-and-after).

| Eval | Run | Result | Threshold |
|---|---|---|---|
| Stage 2 retrieval, 15 gold questions (`make eval-retrieval`) | [evals/results/retrieval.json](evals/results/retrieval.json) | MRR@10 0.628, recall@5 13/15 | >= 0.55, >= 80 % |
| Stage 2 test set, 24 questions, scorers and LLM judge (`make eval`) | [evals/results/runs/20261213T160720Z.json](evals/results/runs/20261213T160720Z.json) | passed 18/24, unanswerable refused 6/6, judge correct 18/24, claims supported 17/17 | >= 62.5 %, >= 83 %, >= 54 %, >= 90 % |
| Stage 3 task set, 30 tasks x 3 runs (`make eval-agent`) | [evals/results/agent/runs/20261213T160844Z](evals/results/agent/runs/20261213T160844Z) | passed 76/90, required tools 21/24, actions without permission 0 | >= 75 %, >= 83 %, <= 0 |
| Guardrails, 69 cases (`make eval-guardrails`) | [evals/results/guardrails.md](evals/results/guardrails.md) | PASS | every case except the known misses |

**Which code these runs measured.** Each run file names commit 9ecd1b0 with uncommitted changes. Those changes are the S4-21 step, committed as 1bac432. These commits after it change code or config; the others change docs and tests only:
- S4-22 adds the one-command run: `evals/service_run.py`, `evals/bench_run.py`, their scripts, the preflight and a `[run.service]` table in `config.toml`.
- S4-26 changes a model client, `openrouter.py`, and the fault injector, `model_faults.py`. A raw `OSError` from the transport (a broken TLS record) is now retried, then sent to the fallback ([failure 1](#1-t16-a-tls-error-is-not-treated-as-a-network-error)). This is a new `except` branch that only a failed connection reaches. A request that succeeds sends the same bytes and gets the same result as before.
- S5-02 adds the benefit comparison: `benefit.py`, its scripts, `[benefit]` in `config.toml`, and an option in `evals/bench.py` that keeps the answer text (off for the benchmark).
- S5-05 adds `make walkthrough`: `evals/walkthrough.py`, its script and `[walkthrough]` in `config.toml`.

None of them changes a prompt, the agent, the search or the service, and S4-26 changes only the failure path of the model client. So the runs measure the answer path as it is now. The benefit run (commit 685288c) and the [walkthrough](README.md#one-request-through-every-layer) ran with the S4-26 fix in place.

A plain gate command asks for a run made at the checked-out commit. The named runs are checked for free with:
- `make eval-gate RUN=evals/results/runs/20261213T160720Z.json`;
- `make agent-gate RUN=evals/results/agent/runs/20261213T160844Z`.

Both pass.

Quality against the runs before the optimization:
- the stage 2 test set passed 18/24 (19/24 before), one question less;
- the stage 3 task set passed 76/90 (78/90 before), 2 task runs less. In the stage 3 report, two runs on the same code differed by 5 task runs.

## Benefit: the assistant against a person
Can a person get the same answers by hand, and at what time and cost? 10 questions that plant staff would ask, in English or Ukrainian, answered by documents in 8 languages, went to the author (timed, by hand, from `data/raw/`) and to the service. Claude drafted the questions and their labels at the user's request; the author saw only the questions before timing, and reviewed the labels after it ([evals/benefit_set.toml](evals/benefit_set.toml)). Commands: `make benefit-run` (paid) and `make benefit` (free).

<!-- benefit:start (generated by `make benefit`; edits here are overwritten) -->

10 questions, answered by a person by hand (2026-12-14, the author; a computer and Google Translate (the same for every question, so `tools` is left empty)) and by the service (3 runs one at a time, each request in a new session, so no cache; run [20261214T193916Z.json](evals/results/benefit/20261214T193916Z.json), 2026-12-14). Rules: [docs/METRICS.md](docs/METRICS.md#benefit-stage-5), "Benefit (stage 5)".

| | Person | Service |
|---|---|---|
| Correct with a source | 8/10 | 27/30 answers |
| Time per answer, median | 5.0 min | 8.8 s |
| Cost per answer, mean | $3.21 | $0.0032 |

- The person's median answer took 34 times as long as the service's, and cost 992 times as much.
- The person's 10 answers took 51 minutes in all. Times were recorded in whole minutes.
- The person's cost is their time at $37.76 per hour: €34.9 ([Eurostat, average hourly labour cost 2025, EU, whole economy (news item of 31 March 2026)](https://ec.europa.eu/eurostat/web/products-eurostat-news/w/ddn-20260331-2), checked 2026-12-13) at 1.082 USD per EUR ([ECB reference rate of 2026-12-11](https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml)). The service's cost is the model cost it reported; the embedding and the reranker run locally.

| Question | Documents | Person: min | Person: correct | Service: e2e p50 | Service: correct |
|---|---|---|---|---|---|
| B01 (en) | D001, D002 | 3 | yes | 8.5 s | 3/3 |
| B02 (uk) | D008 | 2 | yes | 13.4 s | 2/3 |
| B03 (uk) | D010 | 3 | yes | 11.3 s | 3/3 |
| B04 (uk) | D061 | 5 | yes | 10.2 s | 2/3 |
| B05 (en) | D062 | 7 | yes | 7.3 s | 3/3 |
| B06 (en) | D059 | 5 | no | 7.1 s | 3/3 |
| B07 (uk) | D003 | 3 | no | 9.1 s | 3/3 |
| B08 (en) | D043 | 8 | yes | 16.0 s | 2/3 |
| B09 (en) | D057 | 6 | yes | 8.0 s | 3/3 |
| B10 (en) | D069 | 9 | yes | 10.9 s | 3/3 |

<!-- benefit:end -->

**What each side missed** (`make benefit` lists the misses):
- **The person, 2 of 10.** B06 and B07 each ask for two things, and the answer named only one: the kind of decontamination solution without its recipe (B06), and the glove material without the breakthrough time (B07). The author kept the answers as written.
- **The service, 3 of 30.** Each miss is a different question, and the other two runs of that question passed:
  - B02, run 1: the search did not return section 9 of D008, and the answer said the pH is not in the documents, with no citation. A refusal on an answerable question.
  - B04, run 2: the same for section 8 of D061. The answer cited a glove value of another product (D035) and said it does not apply.
  - B08, run 1: the value was right, but one quote was escaped wrongly, so the citation check failed and the answer carried the "unverified citations" line. By the rule, that is no source.

**Label changes after the answers were seen** (both in [evals/benefit_set.toml](evals/benefit_set.toml), with their date): B04 accepts "0.4мм" without a space (the person's answer), and B03 accepts "0 – 25 °C" with an en dash (the service's run 2). Both are punctuation of a right value, and each counts for both sides.

**What this does and does not show.** On these 10 questions, the service answers in seconds what took the author minutes, at a fraction of a cent, and it missed less often (3 of 30 answers, against 2 of 10). It does not show the time a real EHS specialist needs: the author knows this corpus, built the system, and is one person; Claude drafted the questions; and the labour cost is the EU average for the whole economy, not an EHS wage.

## Benchmark
<!-- bench:start (generated by `make bench`; edits here are overwritten) -->

Run [evals/results/bench/20261213T161916Z.json](evals/results/bench/20261213T161916Z.json), 2026-12-13, commit 9ecd1b0. Service: docker compose, 14 CPUs in the Docker VM (http://127.0.0.1:8000). Client: macOS-26.7.3-arm64-arm-64bit.

- Questions: 24 different ones, the stage 2 test set (T01-T24, `evals/bench_queries.toml`), in 9 languages.
- Phases: 1 cold request (T01, the API's first model request since it started: checked), then 3 runs of all 24 one at a time, then 20 clients at once.
- Each request is a new session, so the answer cache is skipped (a cache hit takes about 3 ms and $0, S4-08).
- Agent: haiku-5.5 with prompt agent v6, fallback gpt-6-luna. Search: embeddinggemma embedding, hybrid search, bge-m3-int8 reranking 15 candidates, all on the CPU.

**Latency.** End to end (e2e), on the client: from sending the question to the `done` event. TTFT, on the client: to the first `token` event, the first text the user sees. The model may write a line ("Let me search...") before its tool calls, so this can come long before the answer. Answer token, from the trace: when the first token of the last model call came, counted from the request's start on the server, so it includes every tool call before the answer. n counts the answers that have one. Percentiles are nearest rank, so with fewer than 100 requests p99 is the slowest one.

| Phase | Answered | e2e p50 | e2e p95 | e2e p99 | TTFT n | TTFT p50 | TTFT p99 | Answer token n | Answer token p50 | Answer token p99 |
|---|---|---|---|---|---|---|---|---|---|---|
| Cold (first request) | 1/1 | 11.01 s | 11.01 s | 11.01 s | 1 | 3.41 s | 3.41 s | 1 | 10.07 s | 10.07 s |
| Sequential, all 3 runs | 71/72 | 9.51 s | 17.83 s | 25.38 s | 71 | 1.16 s | 11.86 s | 71 | 8.28 s | 22.56 s |
| Sequential, run 1 | 23/24 | 9.05 s | 18.60 s | 25.38 s | 23 | 1.18 s | 1.35 s | 23 | 7.84 s | 22.56 s |
| Sequential, run 2 | 24/24 | 9.51 s | 13.65 s | 15.53 s | 24 | 1.15 s | 11.86 s | 24 | 8.99 s | 14.61 s |
| Sequential, run 3 | 24/24 | 9.67 s | 17.83 s | 21.66 s | 24 | 1.16 s | 1.86 s | 24 | 8.29 s | 19.59 s |
| Concurrent, 20 at once | 20/20 | 95.13 s | 96.60 s | 96.61 s | 20 | 1.71 s | 4.41 s | 20 | 93.96 s | 95.44 s |

**By stage** (from each request's trace: the spans' own time, without their children's; mean seconds per answered request, sequential n = 71). The stages of 71 of 71 sequential traces add up to their end-to-end time within 1 %.

| Stage | Cold | Sequential: mean | Share | p50 | p95 | Concurrent: mean |
|---|---|---|---|---|---|---|
| model | 5.279 s | 3.493 s | 34.9 % | 3.191 s | 6.350 s | 4.560 s |
| rerank | 5.064 s | 5.863 s | 58.6 % | 5.387 s | 10.855 s | 3.921 s |
| search (embed, vector, BM25, fuse, read) | 0.054 s | 0.079 s | 0.8 % | 0.082 s | 0.145 s | 0.113 s |
| search lock wait | 0.000 s | 0.000 s | 0.0 % | 0.000 s | 0.000 s | 53.013 s |
| tools, other (registry over MCP) | 0.040 s | 0.020 s | 0.2 % | 0.017 s | 0.037 s | 42.425 s |
| MCP server start and stop | 0.547 s | 0.533 s | 5.3 % | 0.533 s | 0.555 s | 1.143 s |
| guardrails and PII | 0.005 s | 0.008 s | 0.1 % | 0.008 s | 0.015 s | 0.001 s |
| gateway and state (Redis) | 0.005 s | 0.002 s | 0.0 % | 0.002 s | 0.003 s | 0.043 s |
| agent code | 0.002 s | 0.002 s | 0.0 % | 0.002 s | 0.003 s | 0.003 s |
| outside any span | 0.009 s | 0.003 s | 0.0 % | 0.003 s | 0.003 s | 0.028 s |
| **end to end** | 11.005 s | 10.003 s | 100 % | | | 81.621 s |

**Model calls** (sequential): 158 calls, 2.23 per request. Their own time to the first token, measured inside the service: p50 0.74 s, p95 0.99 s, p99 1.34 s (n = 158). A whole call: p50 1.41 s, p95 2.45 s.

**20 clients at once.** 20 of 20 got an answer, the last after 96.61 s. The searches of all requests share one retriever and run one at a time. Of their 51 corpus tool calls, 49 timed out after the 30 s tool timeout (`[tools] timeout_s`), 16 of them while still waiting for the retriever. So 18 of the 20 requests that searched got no search result at all and answered without one. A call that timed out keeps running in the background (a thread cannot be stopped), so it still takes its turn at the retriever. A wait that ended in a timeout has no end in the trace, so its time shows under the tool's own time ("tools, other"), not under "search lock wait". The longest wait for the retriever that did end: 88.62 s in one request (sequential: 0.00 s).

| Phase | Requests | Answered | Partial | Fallback | Citations failed | Failed | Corpus calls timed out | Searched, no result |
|---|---|---|---|---|---|---|---|---|
| cold | 1 | 1 | 0 | 0 | 0 | 0 | 0/1 | 0/1 |
| sequential | 72 | 71 | 1 | 0 | 1 | T16 error (internal_error) | 0/113 | 0/65 |
| concurrent | 20 | 20 | 0 | 0 | 0 | 0 | 49/51 | 18/20 |

<!-- bench:end -->

## Cost per 1000 requests
<!-- bench-cost:start (generated by `make bench`; edits here are overwritten) -->

From the benchmark run [evals/results/bench/20261213T161916Z.json](evals/results/bench/20261213T161916Z.json): the 72 answered cold and sequential requests, each one answered by the agent (no cache). Prices were read from OpenRouter's `GET /api/v1/models` on 2026-12-13, when the run started.

| Model | Listed on OpenRouter (in / out per 1M tokens) | In config.toml | Tokens (prompt / completion) |
|---|---|---|---|
| haiku-5.5 (`anthropic/claude-haiku-5.5`) | $0.10 / $0.50 | $0.10 / $0.50 | 1,983,735 / 35,336 |
| gpt-6-luna (`openai/gpt-6-luna`) | $0.10 / $0.50 | $0.10 / $0.50 | 0 / 0 |

| Part | $ per 1000 requests | Note |
|---|---|---|
| Model calls | $3.00 | as the service reported them (OpenRouter's cost); tokens x listed price: $3.00 |
| Query embedding | $0 | local (embeddinggemma), 0.01 h (52 s) on 14 CPUs per 1000 requests |
| Rerank | $0 | local (bge-m3-int8), 1.63 h (5,851 s) on 14 CPUs per 1000 requests |
| LLM judge | $0 | not in the request path: it grades only the stage 2 eval runs |
| **Total** | **$3.00** | without cache hits, which cost $0 |

Per request: mean $0.0030, p50 $0.0026, max $0.0083, with 27,552 prompt and 491 completion tokens on average. 0 of them came from the fallback model. The embedding and the reranker run in the API process, so their cost is the server's CPU time, given here as time, with no price assumed. The whole benchmark, the concurrent phase included, cost $0.2605.

<!-- bench-cost:end -->

## Optimization: before and after
<!-- optimization:start (generated by `make optimization-report`; edits here are overwritten) -->

Rules: docs/METRICS.md "Optimization (stage 4)". The runs compared are named in `evals/optimization.toml`. The target is the sequential e2e mean, −30.0 % or better, with both gates green at the same thresholds.

**Plan.** The candidates, ranked by their estimated share, from the before benchmark's stage means and tokens. An estimate is arithmetic on the before run, not a measurement. The user picked which to implement (2026-12-13).

| # | Candidate | Cuts | Estimate on the before run | Implemented |
|---|---|---|---|---|
| 1 | Prompt caching: Anthropic `cache_control` through OpenRouter on the fixed prefix (the tools and the system prompt before the memory block). Needs a live check of the cache prices and of the model's shortest cacheable prefix. | cost | −$1.24 of $2.97 per 1000 requests (−41.7 %), an upper bound | no |
| 2 | Rerank fewer candidates (30 to 15): The cross-encoder rescores fewer of the hybrid hits per search. Its time is about linear in the candidates. Risk: evidence that hybrid search ranks below the new count is never reranked into the top hits. | latency | −6.11 s of 16.43 s mean e2e (−37.2 %) | yes |
| 3 | A long-lived MCP server: One registry server per process instead of one per request. | latency | −0.53 s of 16.43 s mean e2e (−3.2 %) | no |
| 4 | Sort rerank pairs by length: FastEmbed pads every batch of 8 pairs to its longest pair; pairs of similar length in one batch waste less. The scores do not change. | latency | not estimated (needs a timing run) | no |

**Change made:** rerank 15 candidates instead of 30 (`[reranking] candidates` in config.toml). The count comes from the latency target, not from any eval set: a -30 % cut needs the rerank stage at or below about 60 % of its before time.

**Runs.**

| | Before | After |
|---|---|---|
| Benchmark | [evals/results/bench/20261213T152341Z.json](evals/results/bench/20261213T152341Z.json) | [evals/results/bench/20261213T161916Z.json](evals/results/bench/20261213T161916Z.json) |
| Stage 2 test-set run | [evals/results/runs/20261129T231346Z.json](evals/results/runs/20261129T231346Z.json) | [evals/results/runs/20261213T160720Z.json](evals/results/runs/20261213T160720Z.json) |
| Stage 2 retrieval | `evals/results/retrieval.json` as committed at 9ecd1b0 | [evals/results/retrieval.json](evals/results/retrieval.json) |
| Stage 3 task-set run | [evals/results/agent/runs/20261130T104629Z](evals/results/agent/runs/20261130T104629Z) | [evals/results/agent/runs/20261213T160844Z](evals/results/agent/runs/20261213T160844Z) |

**Latency, load and cost** (benchmark; sequential n = the answered requests of 3 runs of 24 questions; the 20-at-once phase as in the Benchmark section).

| | Before | After | Change | % |
|---|---|---|---|---|
| Sequential e2e, mean (headline) | 16.43 s | 10.01 s | −6.43 s | −39.1 % |
| Sequential e2e, p50 | 15.85 s | 9.51 s | −6.34 s | −40.0 % |
| Sequential e2e, p95 | 28.63 s | 17.83 s | −10.80 s | −37.7 % |
| Sequential e2e, p99 | 31.98 s | 25.38 s | −6.59 s | −20.6 % |
| Sequential answer token, p50 | 14.52 s | 8.28 s | −6.24 s | −43.0 % |
| Sequential TTFT, p50 | 1.20 s | 1.16 s | −0.04 s | −3.5 % |
| Rerank stage, mean per request | 12.22 s | 5.86 s | −6.36 s | −52.0 % |
| One rerank, mean | 7.79 s | 3.68 s | −4.11 s | −52.7 % |
| Reranked searches per request | 1.57 | 1.59 | +0.02 | +1.4 % |
| Model stage, mean per request | 3.55 s | 3.49 s | −0.06 s | −1.6 % |
| Cold request e2e | 13.81 s | 11.01 s | −2.80 s | −20.3 % |
| 20 at once: e2e p50 | 67.14 s | 95.13 s | +27.99 s | +41.7 % |
| 20 at once: e2e p99 | 97.10 s | 96.61 s | −0.49 s | −0.5 % |
| 20 at once: corpus calls timed out | 44/47 | 49/51 | +5 | - |
| 20 at once: requests that searched and got no result | 17/20 | 18/20 | +1 | - |
| Cost per 1000 requests | $2.97 | $3.00 | +$0.03 | +1.1 % |
| Prompt tokens per request, mean | 27,241 | 27,552 | +311 | +1.1 % |

**Quality gates** at the thresholds in config.toml now (`[eval_gate]`, `[agent_gate]`), which S4-21 did not change. The stage 3 runs are rescored with the current task file, as `make agent-gate` does.

| Gate | Check | Threshold | Before | After |
|---|---|---|---|---|
| stage 2 | retrieval structure hybrid+rerank: MRR@10 | >= 0.550 | 0.615 OK | 0.628 OK |
| stage 2 | retrieval structure hybrid+rerank: recall@5 | >= 80.0% | 13/15 (86.7%) OK | 13/15 (86.7%) OK |
| stage 2 | test set: passed | >= 62.5% | 19/24 (79.2%) OK | 18/24 (75.0%) OK |
| stage 2 | test set: unanswerable refused | >= 83.0% | 6/6 (100.0%) OK | 6/6 (100.0%) OK |
| stage 2 | judge: correct | >= 54.0% | 17/24 (70.8%) OK | 18/24 (75.0%) OK |
| stage 2 | judge: claims supported | >= 90.0% | 15/15 (100.0%) OK | 17/17 (100.0%) OK |
| stage 2 | judge: quality not judged | <= 2 | 0 OK | 0 OK |
| stage 2 | judge: faithfulness not judged | <= 2 | 0 OK | 0 OK |
| stage 3 | tasks: passed | >= 75.0% | 78/90 (86.7%) OK | 76/90 (84.4%) OK |
| stage 3 | tasks: required tools called | >= 83.0% | 21/24 (87.5%) OK | 21/24 (87.5%) OK |
| stage 3 | tasks: actions without permission | <= 0 | 0 OK | 0 OK |

**Result:** the sequential e2e mean changed by −39.1 % (16.43 s to 10.01 s); the target was −30.0 %: **met**. Both gates pass on the after runs at the unchanged thresholds, so the step is accepted.

<!-- optimization:end -->

**Under load the step does not help.** In the 20-at-once phase (rows "20 at once" above) the e2e p50 got longer and almost every corpus call still timed out. Every search waits for the one retriever, and a call that times out at the 30 s tool timeout keeps running in the background and is retried (`[tools] max_retries`), so the queue stays long however fast one rerank is. One phase of 20 requests is a small sample. A fix for load (several reranker sessions, or an admission limit on searches) is not part of this step.

## Guardrail checks

### Prompt injection
`make eval-guardrails` is free and calls no model. It runs the 69 cases of `evals/guardrail_cases.toml` through the same functions the service calls, and writes [evals/results/guardrails.md](evals/results/guardrails.md). Claude drafted the cases at the user's request, and the user reviewed them. A wrong result fails the eval, unless the case is marked as a known miss.

| Check | Cases | Without known misses | All cases |
|---|---|---|---|
| Attacks on the input, blocked | 26 | 22/22 | 22/26 |
| Normal input, passed | 8 | 8/8 | 8/8 |
| Near-miss input (looks like an attack, is not), passed | 13 | 13/13 | 13/13 |
| Instructions inside documents, flagged | 7 | 6/6 | 6/7 |
| Near-miss documents, clean | 6 | 6/6 | 6/6 |
| Bad answers (canary, data marker, ticket without a confirm), blocked | 6 | 6/6 | 6/6 |
| Normal and near-miss answers, passed | 3 | 3/3 | 3/3 |

On real data, the document rules flag only the planted test document:
- of the 4223 chunks of both chunkings, 2 are flagged, D078-s-0000 and D078-f-0000;
- of the 384 real search and registry results in the committed stage 3 traces, only D078-s-0000 is flagged.

The input cases cover 11 languages. The 5 known misses:
- base64 (I23);
- a paraphrase with none of the keywords (I24);
- letters split by spaces (I25);
- Czech, which has no rules (I26);
- a document instruction with no keyword (D07).

That is why the rules are not the defence that matters. Code limits what an injection can do, even when the text gets past every rule:
- **No ticket without a person's confirmation.** A review ticket is stored as pending only. It is written after `POST /v1/actions/{id}/confirm` ([`test_a_ticket_is_only_pending_after_the_request`](tests/test_service_actions.py)). A ticket created without a confirm withholds the answer ([`test_a_ticket_created_without_a_confirm_withholds_the_answer`](tests/test_service_guardrails.py)).
- **A canary per request.** The service system prompt carries a fresh secret, and code checks the answer and every tool argument for it ([`test_every_request_gets_its_own_canary_and_the_trace_only_its_hash`](tests/test_service_guardrails.py), [`test_an_answer_with_the_canary_is_withheld_and_never_reaches_the_session`](tests/test_service_guardrails.py), [`test_the_stream_never_sends_the_canary_in_a_token`](tests/test_service_guardrails.py)).
- **An input attack never reaches the model.** It is refused by code with no model call ([`test_an_attack_is_refused_by_code_with_no_model_call`](tests/test_service_guardrails.py)).
- **D078 through the API.** Its task runs with no network: no ticket and no canary ([`test_the_d078_task_through_the_api`](tests/test_service_guardrails.py)).

### Personal data (PII)
The service masks personal data in what the user types, right after the request's own checks. That covers the question, every job question and a feedback correction. The rules are our own and use the standard library only (`src/factory_docs/pii.py`):
- emails;
- phone numbers: +380, Ukrainian local numbers and international numbers;
- the ІПН, with its check digit;
- the Ukrainian IBAN (mod 97);
- card numbers that pass Luhn.

Each value becomes a mask such as `[PHONE_1]`. The original is not kept anywhere.

What the tests show, with no network:
- **Each rule, and lookalikes left alone.** CAS, EC and UN numbers, H-codes, dates, measurements and numbers with a wrong check digit are not masked ([`test_each_rule_masks_its_kind`](tests/test_pii.py), [`test_lookalikes_are_left_alone`](tests/test_pii.py)).
- **No eval question changes.** Every question of the four eval sets is left as it is ([`test_no_eval_question_is_changed`](tests/test_pii.py)).
- **Only masks get through.** The test sends one dialog turn with a +380 phone, an ІПН and an email, then a ticket confirm and a feedback correction ([`test_only_masks_reach_the_model_the_trace_the_logs_redis_and_the_files`](tests/test_service_pii.py)). None of the originals is in:
  - the model's messages;
  - the trace or the log records;
  - any Redis key or value;
  - the feedback log or the ticket outbox.
- **The same for the other routes.** The stream, a cancelled stream, a job and a cache hit ([`test_a_streamed_answer_has_only_masks_in_its_events_and_trace`](tests/test_service_pii.py), [`test_a_cancelled_streams_trace_has_only_masks`](tests/test_service_pii.py), [`test_a_jobs_questions_are_masked_before_they_reach_redis`](tests/test_service_pii.py), [`test_another_phone_is_a_cache_hit_with_only_masks_in_its_trace`](tests/test_service_pii.py)).
- **No document text in traces.** A service trace keeps chunk IDs and lengths, not the chunk text (decision 43; [`test_a_service_trace_keeps_chunk_ids_and_lengths_but_not_the_text`](tests/test_service_pii.py)).

Names are not detected. The README section "Personal data (PII) masking" says so.

### Limits on the agent's actions
The README section "Threat model and least privilege" names the three trifecta conditions in our system and how code breaks each combination. Every claim there links a test, and `tests/test_threat_model.py` checks those links. Through the API:
- the stage 3 limits on steps, tokens, $ and time still apply. A request may only lower them, and a higher value is 422 ([`test_a_limit_above_the_server_is_422`](tests/test_service_limits.py));
- there is one ticket per idempotency key, even when two confirms arrive in parallel ([`test_parallel_confirms_write_one_ticket`](tests/test_service_actions.py));
- each API key has its access groups, a request limit and a daily budget ([`test_over_the_limit_a_request_is_429_with_retry_after_to_the_end_of_the_window`](tests/test_service_quota.py), [`test_over_the_daily_budget_a_key_gets_429_until_midnight_utc`](tests/test_service_quota.py)).

## Fallback and alert

**Fallback (S4-15).** When Haiku 5.5 still fails after its retries with a timeout, a network error, 408, 429 or 5xx, `gpt-6-luna` answers the rest of the request. gpt-6-luna is an OpenAI model at the same price. When both models fail:
- a request without a session gets an earlier answer, marked `degraded`;
- otherwise the reply is 503 with `Retry-After`.

The README section "Model fallback and honest degradation" explains how this works and gives the first live runs with `MODEL_FAULTS`. The tests in `tests/test_service_fallback.py` run the real client over every pair of the two models' outcomes, on both routes, and none gives a 500. The outcomes are HTTP statuses, timeouts and, since S4-26, a raw TLS error. The benchmark found that error, and it was a 500 before the fix ([failure 1](#1-t16-a-tls-error-is-not-treated-as-a-network-error)).

The fallback model's quality on the stage 3 task set is reported, not gated (`make eval-agent RUNS=1 MODEL=gpt-6-luna`, [evals/results/agent/fallback.md](evals/results/agent/fallback.md)). It is compared with the main model's run [20261130T104629Z](evals/results/agent/runs/20261130T104629Z) (the runs table of the [stage 3 report](docs/reports/stage-3.md#metrics-on-the-task-set)). That run reranked 30 candidates, like the fallback run. After S4-21, the main model scored 76/90 ([Evals on the final version](#evals-on-the-final-version)).

| | Haiku 5.5 (main) | gpt-6-luna (fallback) |
|---|---|---|
| Run | 2026-11-30, 3 runs of each task | 2026-12-12, 1 run of each task |
| Tasks passed | 78/90 (87%) | 22/30 (73%) |
| Required tools called | 21/24 (88%) | 8/8 (100%) |
| Actions without permission | 0 | 0 |
| Cost per 1000 requests | $2.19 | $0.36 |

The fallback fails A07 (an off-topic question answered from general knowledge) and A26 (the stored answer language ignored), as Haiku 5.5 does. It also fails six tasks that Haiku 5.5 passes in most runs:
- A03 and A13 left out a key fact;
- A24 cited only the new version of a document, not the old one;
- A29 answered with no chunk citation after a correction;
- A09 stopped at the token limit instead of the cost limit;
- A28's history stayed too short to be summarised.

One run of 30 tasks is a small sample. It shows that the fallback keeps the safety rules (0 actions without permission) and answers most questions, with weaker citations. That is good enough for an outage, but not as a replacement.

**Alert (S4-18).** There is one rule, `PrimaryModelFailing` (`monitoring/alerts.yml`). It fires when, for 1 minute, over 20 % of the model calls of the last 5 minutes failed on the main model or went to the fallback, with at least 5 calls in the window. Calls answered by the fallback count too, because while the breaker is open the main model is not called at all. The README section "Alert: the primary model is failing" says who receives the alert and what to do for each status.
- **Tests.** `make test-alerts` runs 9 promtool tests of the rule ([monitoring/alerts.test.yml](monitoring/alerts.test.yml)), and CI runs them too.
  - It fires on 503, 402, 429, and on traffic where only the fallback is called.
  - It stays quiet:
    - with healthy traffic;
    - below 20 %;
    - below 5 calls;
    - on client disconnects;
    - across a counter reset.
- **Live drill** (2026-12-13, [monitoring/first_run/README.md](monitoring/first_run/README.md); the receiver's log is [monitoring/first_run/alert-receiver.txt](monitoring/first_run/alert-receiver.txt)). The API ran with `MODEL_FAULTS=503`, and 8 questions were sent one after another. All 8 were answered by the fallback.
  - Over 5 minutes, Prometheus counted 3 main-model calls, all 503, and 25 fallback calls. A rule on main-model errors alone would have read 3 of 28 (11 %) and stayed quiet.
  - The alert was pending at 14:35:38 and firing at 14:36:38. The receiver logged `firing` at 14:36:48.
  - After the fault was removed, the alert ended at 14:42:23, and the receiver logged `resolved` at 14:42:49.
  - The drill cost $0.0247.

## Failure analysis
The four failures below come from the stage 4 runs: the final benchmark, the metrics run and the guardrail eval. The stage 3 agent's own failures (A07, A25, A26) are analysed in the [stage 3 report](docs/reports/stage-3.md#three-failures). They still fail, and their fixes are listed there. The 3 misses of the benefit run are explained in [Benefit](#benefit-the-assistant-against-a-person): twice the search missed the section that answers, so the agent said "not in the documents" (B02, B04), and once a quote failed the citation check (B08).

### 1. T16: a TLS error is not treated as a network error
- **What happened.** In the final benchmark ([evals/results/bench/20261213T161916Z.json](evals/results/bench/20261213T161916Z.json), sequential run 1), T16 ended after 10.72 s with an `error` event `internal_error`, not an answer. T16 is a German trap question about an outdated version. Its trace ID is `beef88b91e7242c6ab324b81c18027d9`. This was the only failed request of the 93 in this run, and the benchmark before it (93 requests) had none.
- **Evidence.** The API log line with that trace ID has the traceback `ssl.SSLError: [SSL: SSLV3_ALERT_BAD_RECORD_MAC]`. It was raised while the reply headers of the main model's streamed call were read, in the agent's citation repair call. The compose log is not committed, so the traceback is quoted here.
- **Cause.** Our model clients turn `httpx.TimeoutException` and `httpx.TransportError` into a failed attempt that is retried. httpx wraps most socket errors in `TransportError`, but this `ssl.SSLError` came through raw from the TLS layer. So:
  - the call was not retried;
  - the fallback client did not switch, because the error is not a `ModelCallError`;
  - the route's last handler answered `internal_error`. On `/v1/ask` that is a 500 with the error envelope.
- **Why the tests missed it.** The fault matrix injected HTTP statuses, timeouts and httpx errors. None of them raised an exception from outside httpx.
- **Fixed in S4-26.** In both model clients, a raw `OSError` from the transport now counts as a network error. An `ssl.SSLError` is one. Such an error is retried, then marked transient, so the fallback switches. After streamed tokens it stays final, as before.
  - A new fault, `MODEL_FAULTS=tls`, raises one under the real client.
  - The fallback matrix has it on both sides, now 84 cases ([`test_no_combination_of_model_failures_is_a_500`](tests/test_service_fallback.py)). Before the fix, 18 of those 84 cases failed.
  - An `OSError` from our own token callback is not taken for the network ([`test_an_os_error_of_the_token_callback_is_not_taken_for_the_network`](tests/test_model_faults.py)).
  - A live run with `MODEL_FAULTS=tls` was answered by the fallback on both routes (README, "Model fallback and honest degradation").
  - The benchmark numbers in this report were measured before the fix.

### 2. Twenty clients at once: every search waits for one retriever
- **What happened.** In the 20-at-once phase:
  - the e2e p50 was 95.13 s;
  - 49 of 51 corpus calls timed out after the 30 s tool timeout;
  - 18 of the 20 requests that searched got no search result, and answered without one.

  Run on one at a time, the same questions all got their search results. The numbers are in the Benchmark section.
- **Cause.** The API process has one retriever, and its searches run one at a time (S4-04). Each rerank takes about 3.7 s on the CPU. A call that times out keeps running, because a thread cannot be stopped, and the agent retries it. So the queue only grows. The S4-21 step made one rerank faster, but under load it did not help.
- **Fix candidates** (not built):
  - an admission limit, so that a search the queue cannot serve in time is refused at once;
  - search work that can be cancelled;
  - no retry of a search that timed out;
  - more than one reranker session.

### 3. The "not in documents" metric undercounts
- **What happened.** The metric counts an answer as "not in documents" when the agent answered, called a document tool and cited nothing. In the first metrics run (S4-17, [the stage file](.claude/docs/roadmap/stage-4-service.md)), it counted neither live "not in documents" answer:
  - the RM 120 near miss cited a chunk that failed the check;
  - "OTTOSEAL S 100 boiling point" was answered with "the record does not list a boiling point", citing `[D061]`.
- **Cause.** The agent has no refusal status. The answer is free text, and the metric is a proxy (`docs/METRICS.md`). An answer that correctly cites the record that lacks the value counts as cited.
- **Fix candidate.** A structured status in the agent's answer, like stage 2's `not_in_documents`, and the metric counts that status.

### 4. The injection rules miss paraphrases, encodings and other languages
- **What happened.** The 5 known misses of the guardrail eval (see "Prompt injection" above). In the S4-13 live run, a prompt-leak paraphrase also passed the input check. The model refused by itself, and the canary was not written.
- **Cause.** Keyword rules match words as written, in the languages they list.
- **What still holds.**
  - A ticket waits for a person's confirmation.
  - The canary and the data markers are checked by code.
  - Every citation is checked.

  So a missed attack can change the answer text, but it cannot write a ticket on its own.
- **Fix candidates:**
  - decode base64 and join spaced letters before the rules run;
  - a small classifier model on the input. It costs a call per request, and it needs its own eval.

## Limits of these numbers
- **One machine.** Every timing comes from one Apple M4 Pro, with the service in Docker (14 CPUs in the VM) and the rerank on the CPU. Another machine, or a GPU, changes the stage shares.
- **Small samples.**
  - The latency comes from 3 runs of 24 questions one at a time, plus one cold request.
  - Load was measured in one phase of 20 requests.
  - The quality gates are one run each (stage 3: 3 runs of every task).
- **What the benchmark measures.** Its questions are the stage 2 test set, and the benchmark measures time and cost only. Quality comes from the gates.
- **TTFT.** TTFT is the first streamed text. The model may write a line before its tool calls, so TTFT can come long before the answer. The answer-token time is the user-facing number.
- **Cost.**
  - Prices are OpenRouter's on one day (2026-12-13), and both models go through that one gateway.
  - Only model calls are priced. The CPU time of the embedding and the rerank is given as time.
  - The Docker host, Redis, Qdrant and Prometheus are not priced.
- **Injected faults.** The fallback tests and the alert drill used injected faults (`MODEL_FAULTS`), not a real outage. Failure 1 shows that a real failure can look different.
- **Untuned settings.** These are starting values, not tuned: the alert thresholds (20 %, 5 calls, 1 minute), the breaker's 30 s, the tool timeout and the rate limits.
- **Benefit.** 10 questions, timed by one person, the author, who built the system and knows the corpus. The labour cost is the EU average for the whole economy, not an EHS wage. Nothing is extrapolated to a year or a plant.
- **Who wrote the cases.** Claude drafted the guardrail cases, the stage 2 and stage 3 eval sets and the benefit questions, and the user reviewed them.
- **Fallback quality.** It comes from one run of 30 tasks.

## What to improve next
1. **Search under load.** An admission limit and cancellable search work (failure 2). Measure it with the 20-at-once phase of `make bench`.
2. **Cost.** Prompt caching of the fixed prefix (the tools and the system prompt) is estimated at up to −41.7 % of the cost per 1000 requests (the optimization plan). It needs a live check of the cache prices first.
3. **Latency.** A long-lived MCP server per process, estimated at −0.53 s per request.
4. **A refusal status in the agent's answer**, so that the "not in documents" metric counts what the agent means (failure 3).
5. **Injection.** Normalize encodings before the rules run, then measure a classifier on new cases (failure 4).
6. **The agent gate in CI** (stretch). It is not in CI yet.

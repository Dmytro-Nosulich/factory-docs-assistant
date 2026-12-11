# Stage 4 report: hardened production service

Every number in this report will come from a script in this repo. Stage 4 is in progress, and nothing has been measured yet.

Earlier stages:
- [Stage 1 report](docs/reports/stage-1.md): structured extraction, cloud vs local model.
- [Stage 2 report](docs/reports/stage-2.md): RAG with citations, and evals in CI.
- [Stage 3 report](docs/reports/stage-3.md): an agent with tools, MCP, memory and feedback.

## Evals on the final version
Not measured yet (S4-02, S4-21).

## Benchmark
Not measured yet (S4-20).

## Cost per 1000 requests
Not measured yet (S4-20).

## Optimization: before and after
Not measured yet (S4-21).

## Guardrail checks
Prompt injection (S4-13): `make eval-guardrails` (free, no model call) gives the rates in [evals/results/guardrails.md](evals/results/guardrails.md). The cases in `evals/guardrail_cases.toml` were drafted by Claude at the user's request and reviewed by the user. The full write-up, with the S4-12 PII checks, comes in S4-23.

## Fallback and alert
**Fallback (S4-15).** When Haiku 5.5 fails with a timeout, a network error, 408, 429 or 5xx after its retries, `gpt-6-luna` (OpenAI, the same price) answers the rest of the request. When both fail, a request without a session gets an earlier answer marked `degraded`, otherwise 503 with `Retry-After`. How it works and the first live runs with `MODEL_FAULTS` are in the README ("Model fallback and honest degradation"). The tests in `tests/test_service_fallback.py` cover every pair of the two models' outcomes on both routes, and none gives a 500.

The fallback model's quality on the stage 3 task set (reported, not gated; `make eval-agent RUNS=1 MODEL=gpt-6-luna`, [evals/results/agent/fallback.md](evals/results/agent/fallback.md)), next to the main model's committed run ([evals/results/agent/eval.md](evals/results/agent/eval.md)):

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

One run of 30 tasks is a small sample. It says the fallback keeps the safety rules (0 actions without permission) and answers most questions, with weaker citations. That is good enough for an outage, not as a replacement.

**Alert.** Not built yet (S4-18).

## Limits of these numbers
Not written yet (S4-23).

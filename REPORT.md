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
Not measured yet (S4-15, S4-18).

## Limits of these numbers
Not written yet (S4-23).

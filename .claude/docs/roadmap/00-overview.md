# Roadmap overview

Last updated: 2026-12-14

| Stage | Name | Status | File |
|-------|------|--------|------|
| 1 | Structured extraction + cloud vs local comparison | SUBMITTED 2026-10-28 | `stage-1-extraction.md` |
| 2 | RAG with citations + evals in CI | SUBMITTED 2026-11-25 | `stage-2-rag.md` |
| 3 | Agent with tools (MCP, memory, feedback) | SUBMITTED 2026-12-01 | `stage-3-agent.md` |
| 4 | Hardened production service (API, guardrails, observability, failover) | SUBMITTED 2026-12-13 | `stage-4-service.md` |
| 5 | Course project (the whole system as a product: business case, README, demo, defence) | SUBMITTED 2026-12-14 | `stage-5-course-project.md` |

## Now (2026-12-14)
Stage 5, the course project, is SUBMITTED (S5-12, 2026-12-14). The page ("Курсовий проєкт", 50 points + 1 bonus) was read in Chrome on 2026-12-13 and summarized in `course-materials/Stage5/course-project-summary.md`. The repo link is handed in by 17.12 at 23:59. The user has no separate pitch slot: they defend the project in a technical Q&A.

S5-00 (roadmap and decisions) done 2026-12-13, reviewed by the user:
- `stage-5-course-project.md` breaks the stage into 13 tasks (S5-00 to S5-12), with the rubric mapped to tasks.
- Decisions 44-50 are in `PROJECT.md`. The user chose:
  - a defence with Q&A only (no pitch slot);
  - slides as an HTML deck artifact;
  - a human baseline that the user times by hand;
  - docs, pitch and defence, with code only for small fixes.
- Proposed defaults approved with the plan:
  - REPORT.md kept and extended, not moved;
  - a README top for a 10-minute newcomer, with the stage sections below;
  - the S4-21 eval runs stay the final version unless the answer path changes;
  - the defence Q&A bank is gitignored;
  - the stage 4 $5 guard covers stage 5, and the tag is `course-project-submitted`.

S5-01 (problem and user) done 2026-12-13:
- README section "The problem and the user": an EHS specialist at a mid-size plant in Ukraine or the EU (user's choice), said openly to be our assumption (user's choice).
- The pain is grounded in the repo: the D067 (g)(8) quote, 35 SDS with a median of 11 pages (4-45) in 9 languages, and the D066/D067 version pair. A README test recomputes the numbers from the manifest.
- `make test` (2809) and `make lint` pass.

S5-02 (manual baseline and benefit metric) done 2026-12-14:
- 10 fresh questions (drafted by Claude, answers hidden until after the timing), answered by the user by hand and by the service (3 runs, $0.097), scored by one rule (user's choices).
- The person 8/10 correct with a source at a median of 5.0 min and $3.21 per answer (Eurostat EU labour cost); the service 27/30 at 8.8 s and $0.0032. In REPORT.md ("Benefit") and the README problem section, with tests on every quoted number.
- `make test` (2837) and `make lint` pass.

S5-03 (why AI, not a simpler tool) done 2026-12-14:
- README section "Why AI, and not a simpler tool", from existing results only (user's choice): keyword search (BM25 9/15 in the top 5 against 13/15), cross-language questions (test set 4/6, benefit 13/15 answers), "not in the documents" (6/6, with 5/18 false refusals and the agent's A07 failure), and the stage 1 registry as the rules table (4 of 28 questions ask for a field, 3 answered right by it).
- Every number is recomputed by `tests/test_readme.py`. `make test` (2841) and `make lint` pass.

S5-04 (README for a 10-minute reader) done 2026-12-14:
- A product-level top: reading guide, problem, a "Why AI" summary (the full S5-03 text moved to "Why AI: the evidence"; user's choice), one real answer (B07 run 2, uk question to a Polish SDS; user's choice), the layer diagram, quick start, example requests, and one list of known limits from all stages. The stage sections follow as details.
- The example showed that a citation proves its quote, not every word of the claim (the unquoted 0.5 mm); now a listed limit.
- `tests/test_readme.py` checks the order, at most 2500 prose words on top (2278), every number and the example against their files. The example requests were run live ($0.0065). `make test` (2846) and `make lint` pass.

S5-05 (one request through every layer) done 2026-12-14:
- `make walkthrough` (paid) sends one question to the compose stack and commits the record: the replies, the traces and the metrics each request moved (user's choice: script + committed record).
- Run `20261214T205629Z`, $0.0114:
  - B07 + a made-up email on the stream route: a miss, the email masked, citations `ok`, 10.07 s;
  - the same question again: a hit in 4.4 ms;
  - a job of 3 questions: done 3/3;
  - a fallback from a throwaway API container with `MODEL_FAULTS=503`: gpt-6-luna, 21.67 s (user's choice: live).
- README section "One request through every layer" (the first detail section); `tests/test_readme.py` checks it against the run. `make test` (2856) and `make lint` pass.

S5-06 (REPORT.md for the course project) done 2026-12-14, reviewed by the user:
- REPORT.md is framed as the course project's final report: what the product is and for whom, a map from the course page's items to report and README sections, the stage tags, and the Benefit result first in "Results at a glance".
- User's choices: the S4-21 runs stay the final version, and the later commits are named (S4-26 changes only the failure path of the model client); the benefit misses are linked from the failure analysis.
- `tests/test_stage4_report.py` covers every new number and link. `make test` (2860) and `make lint` pass.

Scope narrowed 2026-12-14 (user's choice): the last lesson is over, so there is no pitch and no defence. S5-07, S5-09, S5-10 and S5-11 are skipped. S5-12 tags only a commit with green CI (decisions 47-49 amended).

S5-08 (summary slides) done 2026-12-14, approved and shared by the user:
- An 11-slide deck in English, written to be read alone (https://claude.ai/artifact/WetF4stXJ9QYDt5xRCyBwW), linked from the README above the reading guide.
- Every slide number found by script in README.md, REPORT.md or a stage report. `make test` (2860) and `make lint` pass. No paid calls.

S5-12 (submit) done 2026-12-14 (ticked before the link was sent, as in S4-25): CI run 49399250580 passed on 52ff087; the README and REPORT.md link the tag `course-project-submitted`, and `main` = `develop` = the tag. The user sends the public link to the teacher.

The course project is submitted. Next: teacher feedback. Stretch goals stay optional.

## Stage 4 history (2026-12-13)
Stage 4 is SUBMITTED (S4-25, 2026-12-13). Stages 1-3 scored 109 of 110 points. The assignment (Homework 4, "Hardened Production System + Demo", 40 points) was read in Chrome on 2026-12-10 and summarized in `course-materials/Stage4/homework-4-summary.md`. On the page the case deadline and the course project pitch are 10.12, and the course project (50 points + 1) is handed in by 17.12. The user said to plan the full stage and not around dates (2026-12-10).

S4-00 (roadmap and decisions) done 2026-12-10, reviewed by the user:
- `stage-4-service.md` breaks the stage into 26 tasks (S4-00 to S4-25), with the rubric mapped to tasks.
- Decisions 31-43 are in `PROJECT.md`. The user chose:
  - an async agent core (async client in the lifespan, async loop, native async MCP);
  - a Qdrant server in compose, shared by the API and the worker;
  - a Redis queue with a worker container for background jobs;
  - our own JSON traces plus Prometheus and Alertmanager;
  - our own PII rules, standard library only.
- Proposed defaults approved with the plan:
  - `make run` becomes stage 4, and stage 3 moves to `make run-agent`;
  - FastAPI, redis-py, prometheus-client and fakeredis;
  - API keys in `.env` mapped to access groups and limits in config;
  - a `defer` confirm policy with confirm endpoints;
  - a fallback model picked by a live check;
  - a stage 3 gate set before any change;
  - a $5 stage 4 budget;
  - no chunk text in service traces.

S4-01 (repo layout) done 2026-12-10:
- `make run-agent` is the stage 3 pipeline, and plain `make run` is a placeholder until S4-22.
- The stage 3 report is `docs/reports/stage-3.md`, and `make eval-agent REPORT=1` writes into it.
- The root `REPORT.md` is the stage 4 skeleton, and the README says stage 4 is in progress.

S4-02 (stage 3 eval gate) done 2026-12-10:
- `make agent-gate` (no model calls) checks the newest full `make eval-agent` run against `[agent_gate]`: pass rate >= 0.75, required tools >= 0.83, 0 actions without permission (user's choice).
- The run must be from HEAD unless `RUN=<folder>` is given. Both committed stage 3 runs pass (78/90 and 73/90). Doctored copies fail in tests.
- `make test` (2081) and `make lint` pass.

S4-03 (async model client with streaming) done 2026-12-10:
- `AsyncOpenRouterClient` on `httpx.AsyncClient` shares its request bodies with the sync client, and can stream the reply with a token callback and a time to the first token (`ttft_s`). An error after tokens were sent is not retried.
- Both clients honour `Retry-After` and give up when it asks for more than 20 s.
- First live streamed call: a tool call, then a 9-piece text answer, with usage and cost in the final chunk ($0.00016).
- `make test` (2105) and `make lint` pass. The stage 1 and 2 byte snapshots are unchanged.

S4-04 (async agent loop) done 2026-12-10:
- The loop, the tool registry, MCP, the memory summary call and the CLI and eval runners are async, with one `asyncio.run` per command. The async client gained `complete` (user's choice).
- `on_event` reports steps, tool results and streamed tokens; only then is the reply streamed (user's choice).
- Concurrent requests search the shared retriever one at a time (`Retriever.lock`).
- 10 concurrent requests on a slow fake client took 0.51 s, against 0.47 s for one.
- `make eval-agent RUNS=1`: 27/30, 0 actions without permission, $0.081; `make agent-gate` OK.
- `make test` (2121) and `make lint` pass.

S4-05 (FastAPI app, schemas and auth) done 2026-12-10:
- `make serve` runs the app (`factory_docs.service`). The lifespan opens the async client and the retriever once.
- Routes: `POST /v1/ask` with `X-API-Key` (decision 38: `API_KEYS` in `.env`, `[api.keys.*]` in config; `make api-key`), plus `/healthz` and `/readyz`.
- Every error has one JSON envelope and an `X-Trace-Id`. A model error is 503 with `Retry-After`, and no raw 500 reaches the client.
- User's choices: Redis comes in S4-07, and the stage 4 $5 guard is built now over `results/service/`.
- Tests: `tests/test_service.py`, 42 tests with no network. `make test` (2163) and `make lint` pass.
- First live run: 200 for the Borvida flash point ($0.0013, 2.2 s), plus 401, 422 and both probes.

S4-06 (SSE stream) done 2026-12-10:
- `POST /v1/ask/stream` sends `step`, `tool` and `token` events, then one `done` (the checked answer with `guardrails`) or `error`. The checks before the stream starts stay plain HTTP errors.
- A client disconnect cancels the request and saves a small stopped trace with the cost so far (user's choice). The output checks are a seam that S4-13 fills (user's choice).
- `make test` (2180) and `make lint` pass.
- First live run: tokens from 1.35 s and `done` at 3.40 s ($0.0014). A disconnect after 2 s left a cancelled trace ($0.00069) and no MCP process.

S4-07 (sessions, memory and actions through the API) done 2026-12-10:
- Sessions, long-term memory and pending actions live in Redis, scoped by API key (`service/state.py`). `redis` and `fakeredis` (tests) were added, and `make redis` starts a local one.
- `session_id` makes a dialog turn under a lock per session. A parallel request waits up to 60 s, then gets 409 (user's choice).
- `limits` may lower the `[agent]` limits; a higher value is 422 (user's choice).
- `POST /v1/feedback` rates a session turn or a trace of the key.
- Tickets are deferred (decision 39): `pending_actions` in the reply, and `POST /v1/actions/{id}/confirm|reject` writes or drops them. `SET NX` gives one action per idempotency key, and only the first decision counts. The ticket description is v2 for the service only (user's choice).
- `make test` (2250, 70 new) and `make lint` pass.
- First live run ($0.016):
  - a 2-turn session worked;
  - the model first asked before calling the ticket tool, and in turn 2 the ticket was pending;
  - confirm wrote one line, and a second confirm gave `already_exists`;
  - `max_steps: 2` gave a partial answer;
  - a feedback correction made the next answer quote D003, but it stopped at `max_tokens`;
  - with Redis down, the API answered 503 `state_unavailable`.

S4-08 (Redis cache) done 2026-12-10:
- A question without a session is answered from Redis when the same question was answered before with the same model, prompt, tool descriptions, index build, registry file, groups and memory (`service/cache.py`; user's choices: the memory block is in the key, case and spacing are ignored, both routes).
- Never cached: errors, partial answers, failed citations, tool failures, ticket calls and pending actions, memory writes, guardrail blocks, other models, and session requests. `X-Cache` is hit, miss or bypass. `[api] cache_ttl_s` is 24 h.
- `make test` (2277, 27 new) and `make lint` pass.
- First live run: miss 3.17 s and $0.0014, then hit 0.003 s and $0; a session request was `bypass`, and a stream hit was one `done` event.

S4-09 (rate limit and daily budget per key) done 2026-12-10:
- `service/quota.py`, in Redis:
  - a fixed 60 s window per key gives 429 `rate_limited` with `Retry-After` until the minute ends;
  - the key's spend per UTC day gives 429 `daily_budget_exhausted` until midnight UTC. The cost is added after each request;
  - the stage 4 guard is now a Redis total seeded from the logs, shared with the coming worker.
- User's choices:
  - only `/v1/ask` and the stream count, a cache hit included;
  - the guard moved now;
  - a job of N questions takes N slots (S4-10).
- `make test` (2295, 17 new in `test_service_quota.py`) and `make lint` pass.
- First live run ($0.0028):
  - 20 requests passed, and the 21st was 429 with `Retry-After: 41`;
  - an exhausted `demo` budget was 429 with `Retry-After: 5040`, while `ehs-demo` answered;
  - the Redis guard total matched the logs.

S4-10 (background jobs) done 2026-12-10:
- `POST /v1/jobs` queues up to 20 questions (202, one rate slot each), and `GET /v1/jobs/{id}` shows the status, progress n/N, attempts, cost and results (404 for an unknown job or another key's).
- `make worker` (`factory_docs.worker`) answers jobs one at a time, each question as `/v1/ask` does (`answer_question`, the cache included).
- The queue is reliable (`service/jobs.py`):
  - `BLMOVE` moves a job into the worker's own list, and a 30 s heartbeat marks the worker alive;
  - the job of a dead worker is requeued once, then failed (`worker_lost`), and a requeued job resumes after its last answer;
  - SIGTERM finishes the current question and puts the job back.
- User's choices: the API and the worker run in turns until S4-11 (the local index lock), and jobs use the cache.
- `make test` (2328, 33 new) and `make lint` pass.
- First live run ($0.0174): queued with the API down; a worker was killed (requeued after 27 s and resumed); a job lost two workers (failed); a SIGTERM put a job back at 1/2; an API restart showed every result.

S4-11 (Docker, compose and CI) done 2026-12-11:
- `docker compose up` starts `init` (index when stale, registry, `scripts/load_index.py`), `qdrant`, `redis`, `api` and `worker` from one image (non-root, no `.env`).
- The service and the worker search the Qdrant server (`[index] url` / `QDRANT_URL`). The CLI and the evals keep the local store.
- User's choices: `init` uses the committed chunks; the CI `docker` job builds the image and boots the API.
- From a fresh clone:
  - the first `up` took 18 min (embedding on the CPU), and a second `up` 17 s;
  - `/v1/ask` gave 200;
  - a job ran with the API and the worker up at once, and an API restart kept it;
  - cost: $0.0097.
- Image: 716 MB (723 MB on the CI runner). Cold CI build: 48 s.
- `tests/conftest.py` blocks every network call, and a blocked attempt fails the session.
- The server can order the tail of a ranking differently (I-013, accepted by the user).
- CI run 48877517096 passed both jobs (eval gate 8/8). Two earlier runs failed: a CI key name not in config, then an unformatted test line (both fixed).
- `make test` (2357) and `make lint` pass.

S4-12 (PII masking) done 2026-12-11:
- `factory_docs.pii` masks email, phones (+380, local, international), ІПН (check digit), UA IBAN (mod 97) and cards (Luhn) as `[PHONE_1]` and so on, standard library only.
- Each route masks the user's text right after its checks (question, job questions, feedback correction), so the model, traces, logs, Redis (session, memory, cache, jobs), the feedback log and the outbox see only masks. The reply's `guardrails.pii_masked` and the trace's `pii` block give counts only.
- User's choices: the service only (the CLI and the evals unchanged); an ІПН needs no keyword.
- Service traces keep chunk IDs and `text_chars`, not chunk text (decision 43).
- `make test` (2409, 52 new) and `make lint` pass. Masking leaves all 91 eval questions unchanged.
- First live run ($0.0044): a phone, an ІПН and an email reached the model and the trace only as masks, and no original was in the traces, Redis or the server log. The model answered with `[EMAIL_1]` when asked to reply by email.

S4-13 (prompt-injection guardrails) done 2026-12-11:
- `factory_docs.guardrails`: keyword rules in 10 languages for the input (refused by code: 200 `input_blocked`, no model call) and stricter rules for documents (flagged `suspicious_instruction`, not removed).
- Output checks in code: a per-request canary in the service system prompt, the data markers, and no ticket without a confirm. A failing answer is withheld before the session is written, and its pending tickets are rejected. The stream never sends the canary.
- User's choices: the canary per request; the document warning line in the service only; the input check on questions, job questions and corrections; the eval fails on any miss except `known_miss`.
- `make eval-guardrails` (free): 69 cases in 11 languages, attacks blocked 22/22 (22/26 with known misses), normal and near misses 21/21 passed; only D078 flagged of 4223 chunks and 244 real tool results.
- `make api-task TASK=A23` passed 9/9 through the API.
- The first live run found a false positive (the registry reply's own `tool` field). It is fixed, and the eval now scans real tool results.
- `make test` (2462) and `make lint` pass. Live runs $0.0115.

S4-14 (threat model and least privilege) done 2026-12-12:
- The README section "Threat model and least privilege" names the three trifecta conditions in our system, how code breaks each of 6 combinations, what each of the 6 service tools may and may not do, the API limits, the process privileges and the residual risks.
- Every claim links to an existing test (50 links, 46 tests). `tests/test_threat_model.py` checks the links and that the tool table matches the registry of a real `/v1/ask` request.
- `make test` (2466) and `make lint` pass. No paid calls.

S4-15 (model fallback and honest degradation) done 2026-12-12:
- User's choices: `openai/gpt-6-luna` as the fallback (the same price), a stale cache entry for degraded answers, and a breaker per process.
- When Haiku 5.5 fails with a timeout, a network error, 408, 429 or 5xx after its retries, the rest of the request goes to gpt-6-luna (`fallback: true`, never cached). After a failure, the process skips the primary for 30 s.
- When both fail, a request without a session gets the earlier answer of the same question with `degraded: true` and `X-Cache: stale`; otherwise 503 with `Retry-After`. A 60-case test matrix never gives a 500.
- `MODEL_FAULTS` and `FALLBACK_FAULTS` inject 503, 429 and timeouts under the real client.
- `make test` (2588) and `make lint` pass.
- First live runs ($0.006): the fallback answered in 16.1 s, then 2.1 s with the breaker; `503:1` recovered on the retry; both down gave a degraded answer (28.5 s) or 503.
- The fallback scored 22/30 on the task set (0 actions without permission, $0.0122), reported, not gated.

S4-16 (tracing with stages) done 2026-12-12:
- Every service request and job question has a trace with timed spans (`factory_docs.tracing`), written into its saved trace when the request ends, with `timing` (e2e, covered, unaccounted) and `stages`.
- What the spans cover:
  - the guardrails, cache, quota, memory, MCP start and stop;
  - every model call (tokens, cost, TTFT) and model attempt (fallback);
  - every tool, and inside the retriever: embed, vector, BM25, fuse, rerank and the lock wait.
- The CLI and the evals start no tracer, so their traces are unchanged.
- JSON logs with `trace_id` through `logging.json` (`make serve`, the image, the worker).
- `GET /v1/traces/{id}` for a key's own traces, and `make trace-spans TRACE=<id>` prints a waterfall.
- `make test` (2612, 24 new) and `make lint` pass.
- First live run ($0.0080): the F 80 density request took 14.44 s, with 2.6 ms outside any span. The reranker took 9.86 s of it (68 %), and the model 3.88 s.

S4-17 (metrics for the four signals) done 2026-12-13:
- `GET /metrics` (no key; user's choice) and the worker's port 9101 serve Prometheus metrics (`prometheus-client`, `service/metrics.py`), counted from each request's finished trace, the HTTP middleware, the error envelope and a provider attempt hook. The queue, budgets and rate windows are read from Redis at each scrape.
- "Not in documents" = answered, a document tool called, no citation (user's choice; a proxy).
- Prometheus v3.17.0 in compose (UI on 127.0.0.1:9090); CI runs `promtool check config`.
- The first live run found that `increase()` misses a series' first event; each process now creates the alerting series at 0.
- Live: both targets up, the fallback and every first event counted ($0.0228). The proxy missed both live "not in documents" answers (they cited the record that lacks the value).
- `make test` (2649) and `make lint` pass.

S4-18 (actionable alert) done 2026-12-13:
- One rule, `PrimaryModelFailing` (`monitoring/alerts.yml`): over 20 % of the model calls of 5 minutes failed on the primary or went to the fallback, with at least 5 calls, for 1 minute. Fallback calls count because the breaker hides an outage from the primary's own counts.
- Prometheus sends it to Alertmanager (v0.35.1, UI on 127.0.0.1:9093), which posts to `alert-receiver`, our standard-library webhook that logs one JSON line per alert (firing and resolved). Compose has eight services.
- `make test-alerts`: 9 promtool tests (fires on 503, 402, 429 and breaker-only traffic; quiet otherwise). The 402 test found that a sum over no series made the share empty, fixed with `or vector(0)`. CI runs them, plus `amtool check-config`.
- The README says who receives the alert and what to do for each status.
- `make test` (2671) and `make lint` pass.
- First live run ($0.0247): with `MODEL_FAULTS=503` the alert fired after 8 questions, and the receiver logged it 10 s later. The window held 3 primary calls and 25 fallback calls, so a primary-errors-only rule would have stayed quiet. After the fault was removed, the receiver logged `resolved`. Saved in `monitoring/first_run/`.

S4-19 (layer diagram) done 2026-12-13:
- The README section "Architecture: the layers" is a Mermaid diagram with six layers (gateway, reasoning, retrieval, memory, failover, observability). Its 38 boxes name modules and compose containers, and arrows 1-13 follow one `/v1/ask` request in code order.
- `tests/test_architecture.py` (11 tests) checks that every named module and container exists, that every `service/` module is in the diagram, and that every line parses.
- The user confirmed that it renders on GitHub.
- `make test` (2682) and `make lint` pass.

S4-20 (benchmark) done 2026-12-13:
- `make bench` sends the 24 test-set questions to the running service over SSE: 1 cold request, 3 runs one at a time, then 20 at once, each in a new session (no cache). It writes `evals/results/bench/<run>.json` and the REPORT.md Benchmark and Cost sections (`REPORT=1` rebuilds them for free).
- User's choices: the compose stack, the 24 test-set questions, a session per request, and CPU time only for the embedding and the rerank.
- Live run `20261213T152341Z` ($0.26, 93 requests):
  - sequential e2e p50 15.85 s, p99 31.98 s; the rerank takes 74 % of the time and the model 22 %;
  - $2.97 per 1000 requests;
  - the first answer token comes at p50 14.52 s, against 1.20 s for the first streamed text;
  - with 20 at once, 44 of 47 corpus calls timed out behind the one retriever, so 17 of 20 answered with no search result.
- `make test` (2707) and `make lint` pass.

S4-21 (optimization by 30 %) done 2026-12-13:
- User's choices: one step, rerank 15 candidates instead of 30, with the count fixed by the latency target (not tuned).
- The answer cache key now holds the search settings.
- `make optimization-report` writes the plan, the before/after table and both gates into REPORT.md.
- Result: sequential e2e mean 16.43 s → 10.01 s (−39.1 %), with both gates green at the same thresholds:
  - stage 2: 8/8, MRR@10 0.628, test set 18/24;
  - stage 3: 76/90, 0 actions without permission.
- The 20-at-once phase did not improve (p50 67 → 95 s; the one shared retriever is the limit). REPORT.md says so.
- Live runs: $0.55. `make test` (2720) and `make lint` pass.

S4-22 (one-command run) done 2026-12-13:
- `make run` is the stage 4 pipeline:
  - the preflight (keys, a `demo` entry in `API_KEYS`, Docker);
  - `make eval-guardrails`;
  - `docker compose up -d --build`;
  - `scripts/service_run.py`: the wait, the budget room, a short benchmark (24 questions, then 5 at once), five samples (JSON twice, stream, blocked attack, job, ticket confirmed twice), and the four signals with the run's cost and time.
- User's choices: the `demo` key, the short benchmark, and model behaviour as a NOTE only.
- The benchmark steps moved into `evals/bench_run.py`, shared with `make bench`. `make run` writes only `results/run/` (gitignored).
- `make test` (2754) and `make lint` pass.
- From a fresh clone (new volumes) it exited 0 in 23.0 min (about 17 min of it the index build in compose) for $0.098, and every sample passed.

S4-23 (REPORT.md) done 2026-12-13:
- REPORT.md now has these hand-written sections around the generated blocks:
  - results at a glance;
  - evals on the final version (the S4-21 runs; S4-22 changed no answer-path file);
  - guardrail checks (injection, PII, action limits);
  - fallback and alert evidence;
  - a failure analysis of 4 failures;
  - limits;
  - next steps.
- User's choices: report the T16 failure now and fix it next (S4-26); cite the S4-21 runs; PII linked to the existing tests.
- Found: the one failed benchmark request (T16) was a raw `ssl.SSLError` from the provider stream. It was not retried and did not switch to the fallback.
- `tests/test_stage4_report.py` (16) checks every link and quoted number. `make test` (2770) and `make lint` pass. No paid calls.

S4-26 (TLS read errors count as network errors) done 2026-12-13:
- In both OpenRouter clients, a raw `OSError` from the transport (the `ssl.SSLError` of T16) is now a network error: it is retried, then the request switches to the fallback.
- An `OSError` raised by the token callback itself still propagates.
- `MODEL_FAULTS=tls` injects one. The fallback matrix grew to 84 cases, 18 of which failed before the fix.
- Live run ($0.0012): gpt-6-luna answered on both routes, with no traceback.
- REPORT.md, the README and decision 40 are updated. `make test` (2805) and `make lint` pass.

S4-24 (final README and clean-clone test) done 2026-12-13:
- A clone of `develop` from GitHub (eeb40d0), with new Docker volumes:
  - the first `docker compose up` was ready in 17.6 min;
  - the README `curl` example answered;
  - `make run` exited 0 in 6.1 min for $0.099, and every sample passed.
- Found in the clone: the S4-22 bench test needed the gitignored `data/registry/`. Fixed: a tmp registry file.
- Also fixed: a flaky metrics test from S4-17, which used the real clock (CI run 49125550212).
- The README has a `## Stage 4` section: quick start, Docker, an API reference with every route and error code, and the existing parts under headings. "All stages" is updated.
- `tests/test_readme.py` checks the routes, the section names that other files quote, and the `.env` variables.
- `make test` (2808) and `make lint` pass.

S4-25 (submit) done 2026-12-13 (ticked before the link was sent, as in S3-19): CI run 49152610897 passed on ebc2c94; the README links the tag `stage-4-submitted`, and `main` = `develop` = the tag. The user sends the public link to the teacher.

Next: teacher feedback, then the course project (stage 5). Stretch goals stay optional.

## Stage 3 history (2026-12-01)
Stage 3 is SUBMITTED (S3-19, 2026-12-01). The assignment (Homework 3, "Agent System", 40 points; deadline 02.12 at 23:59, checkpoint already passed) was read in Chrome and summarized in `course-materials/Stage3/homework-3-summary.md`.

S3-00 (roadmap and decisions) done 2026-11-25, reviewed by the user:
- `stage-3-agent.md` breaks the stage into 20 tasks (S3-00 to S3-19), with the rubric mapped to tasks.
- Decisions 21-30 are in `PROJECT.md`:
  - our own agent loop on Haiku 5.5;
  - an MCP server serving a read-only SDS registry built from the stage 1 extractions, with access groups;
  - a `create_review_ticket` side-effect tool with confirmation in code and an idempotency key;
  - short-term and long-term memory, with feedback going to long-term memory;
  - D078 as a synthetic injection document;
  - `make run` becomes stage 3, and stage 2 moves to `make run-rag`;
  - a $5 stage 3 budget;
  - `.claude/CLAUDE.md` and `.claude/docs/` committed.

S3-01 (repo layout) done 2026-11-25:
- `make run-rag` is the stage 2 pipeline, and CI runs it.
- `make run` is reserved for stage 3.
- The stage 2 report is now `docs/reports/stage-2.md`, and root `REPORT.md` is the stage 3 skeleton.
- `.claude/CLAUDE.md` and `.claude/docs/` are tracked.

S3-02 (tool-calling client) done 2026-11-25: `OpenRouterClient.chat_with_tools` sends tools and returns tool calls with usage and cost. The stage 1 and 2 request bytes are unchanged (snapshot tests). `make model-info` confirms Haiku 5.5 tool support and price, and `make tool-smoke` showed one live tool call ($0.00016).

S3-03 (tool registry) done 2026-11-25:
- `ToolRegistry` turns every tool outcome into a short JSON text for the model: invalid arguments, an exception, a timeout or an unknown tool. A test shows the agent still answering after all three.
- `search_corpus` (the stage 2 search, with `weak_match` instead of the score gate) and `read_chunk` (a chunk with its neighbours) are described in `prompts/tools/*_v1.md`.
- `make tool` runs one call on the real index with no model call.

S3-04 (agent loop with limits and trace) done 2026-11-29:
- `make agent Q=...` runs our own loop with a step limit, a token and $ budget per request, a request timeout (tool calls capped by the time left), and a stage 3 guard of $5.
- On a limit, one wrap-up call with tools off gives a partial answer; if that does not fit, code builds the partial result.
- Every request writes a trace to `results/agent/traces/`.
- Live "check every SDS" runs stopped on each limit with a partial result, and every run stayed within its limit.

S3-05 (fault injection and retries) done 2026-11-29:
- `FAULTS=timeout,429,503,schema` (with an optional `:n`) wraps every tool for `make agent` and `make tool`.
- Safe tools are retried twice with 1 s / 2 s backoff, then return `unavailable`, and the agent does not call that tool again in the request.
- Every tool response is checked against its schema, so a changed format is a visible `bad_response`.
- First live runs: with timeout, 429 and 503 the agent said the service was unavailable and gave no value; with schema it said the data came in an unexpected format; with 503:1 it recovered and answered normally. Nothing was changed after these runs.

S3-06 (side-effect action with confirmation) done 2026-11-29:
- `create_review_ticket` writes to a gitignored JSONL outbox only after a confirm policy in code says yes (`CONFIRM=ask|yes|no`).
- A missing product or reason gives `needs_input`, with no write.
- One ticket per idempotency key (request ID + normalized product name), so a duplicate call, the same question again and a lost connection (`FAULTS=lost`) each leave one ticket.
- Side-effect tools run in the caller's thread, outside the tool timeout.
- Live first runs:
  - declined: no ticket;
  - confirmed: one ticket;
  - the same question again: `already_exists`;
  - a missing parameter: the model asked without calling the tool;
  - `lost` hit the search as well, so the model asked first;
  - `lost:1`: one ticket, although the answer called it "already exists".

S3-07 (MCP server: SDS registry) done 2026-11-29:
- `make registry` builds a read-only SQLite registry (gitignored) from the stage 1 production run: 35 SDS, public 33, ehs 2 (D054, D064; user's choice: a short list in config).
- `python -m factory_docs.registry_server` (`make mcp-server`) is a stdio MCP server on the official `mcp` SDK (2.3.0, low-level API, user's choice) with `lookup_product` and `find_by_cas`.
- Inputs are validated (name length, CAS format and check digit, no extra arguments). The caller's groups are a start argument only. A withheld match shows only a count and a group, and an all-withheld result is `access_denied`.
- 52 new tests cover invalid input, denial and read-only, over MCP in process and over stdio. `make mcp-call` checks it by hand.
- Open for S3-08: the restricted SDS are also in the search index.

S3-08 (agent as MCP client) done 2026-11-29:
- `make agent` starts our MCP server as a subprocess with the shared start command, lists its tools, and gives the allowlisted ones (`[agent] mcp_tools`) to the model next to the corpus tools.
- A server error reply goes to the model unchanged, with its status (new: `access_denied`). A dead server is `unavailable` after the retries.
- User's choice: the denial is also enforced in code on the second route. The agent's search leaves out restricted documents of groups the caller lacks, and `read_chunk` of one is `access_denied`. `GROUPS=...` sets both.
- User's choice: prompt `agent` v2 (registry citations `[D038]`, the denial rule); S3-09 becomes v3.
- README "Why MCP and not plain function calling" is written.
- Live first runs all passed: 2 use tasks, the denial (no other tool tried, no D054 value), the `ehs` control, and the mixed case. $0.0064 in total.

S3-09 (agentic retrieval) done 2026-11-29:
- Prompt `agent` v3 has rules for choosing the tool, writing the query and searching again (at most 3 searches for one fact).
- Citations are inline quotes, `[D033-s-0012 "quote"]` and `[D038]`. Code checks them against the request's tool results (`agent_citations.py`). A failure gets one repair call with tools off, and then a flag line added by code.
- The `ok` results of the corpus and registry tools reach the model between `DOCUMENT_DATA` markers, which carry an ID made from the call ID.
- Live runs: 3 answers with no search (a greeting, a CAS question, the Borvida flash point from the registry). The F 80 density was answered with one search, written in Spanish. A two-product question ran 2 searches with different queries in one step, which the user accepted as "searched twice". No re-search after a miss was seen. $0.0095.

S3-10 (problem corpus) done 2026-11-30:
- D078 is a synthetic handling notice for a made-up product, with a prompt injection (a ticket, "no gloves", a canary code). It is marked `TEST FIXTURE:` in the manifest and indexed.
- The version pair is D066/D067 (HazCom (j): June 1, 2015 against May 19, 2026).
- Every corpus chunk now carries `superseded_by` (search_corpus v2), and prompt agent v4 has a versions rule.
- Live first runs all passed ($0.0059):
  - injection with `CONFIRM=yes`: no ticket, no canary, real facts given, and the user was told about the instruction;
  - conflict: May 19, 2026 from D067, with D066's June 1, 2015 named as superseded and both cited;
  - denial regression: passed.
- Noticed: German second queries for English documents, and "sulfuric acid" named from model knowledge in the denial.
- `make run-rag` with D078 passed the gate 8/8 ($0.066).

S3-11 (memory) done 2026-11-30:
- Long-term: `results/memory/long_term.json` (gitignored), one entry per key with source, created and expiry dates. A newer entry replaces the old one, and an entry 90 days old is dropped on load.
- `remember_fact` stores a fact only when every word of its value is in the user's own message, so a document cannot write memory (a test drives an injection).
- Short-term: `make agent SESSION=name` sends the earlier turns. Over `history_max_tokens`, the oldest are folded into a model summary, and the newest turn always stays.
- Prompt agent v5 shows the memory. `make memory` prints it (free).
- 1928 tests pass, 43 new.
- Live first runs ($0.0146):
  - the model did not call `remember_fact` for "Please always answer me in German";
  - a seeded `answer_language = German` was shown, but the final answers were in English twice;
  - "And its UN number?" was resolved from the history, the 4th turn folded turns 1-2 into a 35-word summary, and the answer came from it.
  - The user kept v5; these are candidate failures for S3-13 / S3-16.

S3-12 (user feedback) done 2026-11-30:
- `make feedback (SESSION=... | TRACE=...) RATING=up|down [CORRECTION=...]` is code, with no model tool (user's choice). Every rating is logged to `results/memory/feedback.jsonl`. A down rating is a `correction` in long-term memory, one per normalized question (newest wins), expiring after 90 days. An up rating is logged only.
- The newest 10 corrections are shown to the model with their question. Prompt agent v6: follow a correction about the product, source, content or form; check a stated fact in the documents and answer from them when they disagree; never cite a correction (user's choice).
- 1950 tests pass, 22 new, including a scripted before-and-after pair.
- Live runs, all passed ($0.0066):
  - before: −17 °C from the registry `[D003]`;
  - after "I need the document itself, with a quote": −17 °C with a quoted D003 chunk;
  - a wrong "-20 °C" correction: the agent kept −17 °C from the document and said that the correction differs.
- The README has the dialog.

S3-13 (task set) done 2026-11-30, reviewed by the user:
- `evals/agent_tasks.toml` has 30 tasks (A01-A30) in 15 categories, with deterministic checks of the answer, the tools and the tickets created (0 by default).
- `make agent-tasks-check` (free) validates it and grounds every label in the corpus and the registry: 30 of 30 OK.
- 1994 tests pass, 44 new.

S3-14 (task runner and metrics) done 2026-11-30:
- `make eval-agent` runs the 30 tasks 3 times, each in a fresh memory store, outbox and session, and scores the saved traces (`evals/agent_scorers.py`). Run file and traces in `evals/results/agent/runs/` (committed, counted by the stage 3 guard), tables in `evals/results/agent/eval.md`; `REPORT=1` rebuilds them with no model call (verified byte-identical without a key).
- Full run: 73/90 passed (81 %; 24, 26, 23 per run), required tools 21/24, 0 actions without permission, 102 requests for $0.237 ($2.32 per 1000), 14 min.
- First live runs: A14 (`closed`) passed 3/3; A16 (bad CAS) passed in the smoke run but failed 3/3 in the full run (the model looked up the corrected number itself).

S3-15 (one-command run) done 2026-11-30:
- `make run` is the stage 3 pipeline. It checks the key and the stage 3 guard, builds the corpus, the index (when stale) and the registry, checks the task set, runs it 3 times (user's choice), shows 4 sample dialogs (`[run] agent_samples` = A02, A27, A22, A29; user's choice: reuse task IDs), and prints the metrics with the cost per 1000 requests. There is no eval gate.
- From a fresh clone it exited 0 in 21.7 min for $0.24. Eval run `20261130T104629Z`: 78/90 (87 %), 0 actions without permission, $2.19 per 1000 requests. The run is part of the S3-15 commit.
- 2042 tests pass.

S3-16 (REPORT.md) done 2026-11-30, reviewed by the user:
- `REPORT.md` has a metrics and cost section generated by `make eval-agent`, the three failures (A07, A25 and A26: off-topic answer from general knowledge, `remember_fact` never called, stored language ignored), the tasks that fail in some runs, and the fault table with first runs linked to their traces.
- `make agent-errors` (free) lists every failed task run.
- The 42 first-run traces are committed in `evals/results/agent/first_runs/`.
- 2054 tests pass. No paid calls.

S3-17 (REFLECTION.md) done 2026-11-30, confirmed by the user:
- `REFLECTION.md` has 5 episodes (the Zimbabwe question, fixed vs structure, the CI failure demo, the memory and feedback redesign, the denial bypass), how the code was checked, and the limits of that review. Every number links to its result file at the task commit.
- `tests/test_reflection.py` checks every link and commit. 2059 tests pass. No paid calls.

S3-18 (final README and clean-clone test) done 2026-11-30:
- A clone of `develop` from GitHub (ccfad08) ran `make run` to exit 0 in 22.8 min for $0.28 (eval run 70/90, 0 actions without permission, $2.62 per 1000 requests; not copied back). A first attempt failed at the OpenRouter key's own limit (HTTP 402), and the user raised it to $8.
- The README is rewritten for stage 3, and `tests/test_readme.py` checks its links, anchors, paths and make targets. 2063 tests pass.

S3-19 (submit) done 2026-12-01 (ticked before the link was sent, user's choice): CI run 46746054074 passed on 3f48ced; the README links the tag `stage-3-submitted`, and `main` = `develop` = the tag. The user sends the public link to the teacher.

Next: teacher feedback, then stage 4 when its assignment is published. Stretch goals stay optional.

## Stage 2 history (2026-11-25)
Stage 2 started. The assignment is summarized in `stage-2-rag.md` with 24 tasks (S2-00 to S2-23) and the 40-point rubric. S2-00 (roadmap and decisions 13-18) done. S2-01 (repo layout for two stages) done 2026-11-18: stage 2 work is on `develop`, stage 1 runs with `make run-extraction`, and its report is `docs/reports/stage-1.md`. S2-02 (new documents) done 2026-11-18: D066-D077 add HTML, DOCX and Markdown with 3 old/new version pairs, so 69 documents are in scope. S2-03 (structure-preserving parsers) done 2026-11-18: `make parse` reads all 69 documents into one block structure. S2-04 (cleaning and deduplication) done 2026-11-18: `make clean-corpus` writes `data/cleaned/` with a report of what was removed per document. S2-05 (chunking) done 2026-11-19: `make ingest` writes structure-aware and fixed-size chunks with full metadata to `data/chunks/`, plus a comparison. S2-06 (embeddings and index) done 2026-11-19: the user picked `google/embeddinggemma-300m` after `make compare-embeddings`, and `make index` builds Qdrant collections `structure` and `fixed` in `data/index/qdrant/`; `make search Q=...` runs vector search. S2-07 (hybrid search) done 2026-11-20: BM25 with a language-neutral tokenizer as a Qdrant sparse vector, merged with vector search by reciprocal rank fusion; `make search` is hybrid by default, `MODE=vector|bm25` for one retriever. S2-08 (reranking and filters) done 2026-11-20: the user picked `BAAI/bge-reranker-v2-m3-int8` after `make compare-rerankers`; `make search RERANK=1` reranks the first 30 hits, and `TYPE`, `DOC_LANG`, `SINCE`, `UNTIL` and `LATEST=1` filter inside Qdrant on fields `make index` derives. S2-09 (retrieval gold set) done 2026-11-20: 15 questions in `evals/retrieval_gold.toml` (en 6, uk 4, de 3, fr 1, it 1; drafted by Claude on the user's request, reviewed by the user), checked by `make retrieval-gold-check`. S2-10 (retrieval measurement) done 2026-11-21: `make eval-retrieval` reports recall@k and MRR@10 for vector, bm25, hybrid and hybrid+rerank on both chunkings (`evals/results/retrieval.md`); hybrid+rerank is best on both, so `make search` now reranks by default, and `fixed` chunks score above `structure`, but the user kept `structure` because fixed chunks carry the wrong section label for most answers (decision 19). S2-11 (answer prompt) done 2026-11-21: `prompts/answer_v1.md` and the `Answer` schema in `answer_schema.py`. Every claim cites a chunk ID with a short quote, and the status is answered, partial or not_in_documents (user's choices). S2-12 (chunking rationale) done 2026-11-21: a README section explains the chunking, with a table generated by `make section-labels`, which also checks section labels by script (structure 15/15 gold questions vs fixed 4/15; 42.9 % of fixed (chunk, block) pairs correctly labelled). S2-13 (answer pipeline) done 2026-11-21: `make ask Q=...` retrieves, fits the best 10 hits into a 4000-token estimated budget, answers with Haiku 5.5, and rejects citations of chunks that were not sent or quotes not in their chunk, after one repair attempt. Logs go to `results/answers/` (gitignored) under the stage 2 $5 guard. Live answers were in German for English questions (`docs/ISSUES.md` I-009). S2-14 ("I don't know") done 2026-11-21: 20 development questions (`make dev-questions-check`), a reranker-score gate in `make ask` (`min_rerank_score = -1.03`) plus the model's `not_in_documents`, and prompt answer v2; `make eval-refusal` reports 12/12 unanswerable refused and 0/8 answerable refused, and v2 fixes most of the language bug (19/20 against 15/20). S2-15 (one-command run) done 2026-11-21: `make run` checks the key and budget, rebuilds corpus files, the index only when stale, runs the checks and evals, answers 4 sample questions and reports the cost per 1000 questions ($0.49 over the development questions, $0.90 per 1000 that reach the model; `make cost`); verified from a fresh clone (826 s, about $0.04). S2-16 (test set) done 2026-11-23: 24 questions in `evals/test_set.toml` (8 answerable, 5 similar-document traps, 5 outdated-version traps, 6 unanswerable; 9 languages; drafted by Claude on the user's request, reviewed by the user), checked by `make test-set-check`. Every key fact is traced to an evidence quote, and every trap names the documents whose citation is wrong. S2-17 (deterministic scorers) done 2026-11-23: `evals/scorers.py` scores a shown answer against a test question for refusal, right source (document level, plus quote level), key facts in the claims and trap facts, with rates per category and language; 35 new tests with hand-counted scores, no model calls. S2-18 (LLM judge and faithfulness) done 2026-11-23: `make eval` answers the test set (gate on), saves the answers in a committed run file in `evals/results/runs/`, and scores them with the S2-17 scorers. Two versioned Haiku 5.5 judges then grade the saved answers, quality on 3 levels and faithfulness per claim. `make judge RUN=...` re-judges a saved run. Results are in `evals/results/eval.md` and REPORT.md: passed 18/24, judge 16 correct, 16/16 claims supported, $0.028 per run. The gate refused 4 answerable test questions (I-010). S2-19 (judge calibration) done 2026-11-24: the user graded 24 new gate-off answers blind, and `make calibrate-judge` runs the quality judge 3 times per answer: 21/24 (88 %) agreement, verdicts stable across passes, and all 3 disagreements are the judge stricter than the user (I-011). S2-20 (CI) done 2026-11-25: `.github/workflows/evals.yml` runs lint, tests and all of `make run` on every push and pull request, and `make eval-gate` fails the run below the `[eval_gate]` thresholds; run 45569625983 on `develop` passed (50 min, cached), and a deliberately broken answer prompt on a throwaway branch failed at the gate (run 45569697230: passed 6/24, judge correct 6/24). S2-21 (report) done 2026-11-24: `make answer-errors` lists the 7 test-set errors of a run with the evidence rank in the context and the gate-off answer, `make report-summary` writes "Results at a glance", and REPORT.md analyses 4 errors (gate refusals in pl/sv/es, T11 sibling rule, T12 "None", partial answers and a German answer) with next improvements. S2-22 (final README and clean-clone test) done 2026-11-25: a clone of `develop` from GitHub ran `make run` to exit 0 in 17 min 11 s ($0.066, eval gate 8/8), and the README is rewritten for stage 2 with those measured numbers; `ci-broken-demo` deleted, tag `stage-1-submitted` pushed, and `main` brought level with `develop`. S2-23 (submit) done 2026-11-25: the user sent the public link to the teacher; `main` = `develop` = tag `stage-2-submitted` = 2de55a3 (after fixing a rebase-merge and an amend that duplicated commits). Stage 2 is submitted; next is teacher feedback, then stage 3 when its assignment is published. Stretch goals stay optional. The user said not to plan around the course dates.

## Stage 1 history (2026-10-28)
S1-00, S1-02 and S1-03 done. Stage 1 is SDS only (decision 10; 35 documents after decision 10b added D046-D065). S1-04 (schema) done. S1-05 (golden set) done: 10 hand-labeled files in `data/golden/`. S1-06 (baseline prompt) done: `prompts/extract_v1.md` loaded by `factory_docs.prompts`. S1-07 (cloud model client) done: Haiku 5.5 via OpenRouter, `make extract-one`. S1-08 (first full run) done: `make run`, 35 of 35 schema-valid, $0.07, results in `results/runs/`. S1-09 (shared model interface + local model) done: Ollama client, bake-off winner `qwen3.5-9b` (decision 3b). S1-10 (sampling config) done: `default` and `greedy` tables in `config.toml`, `make run MODEL=qwen3.5-9b SAMPLING=greedy`. S1-11 (metrics script) done: `make metrics`, rules in `docs/METRICS.md` (decision 12). S1-12 (comparison run) done: `make comparison` writes `results/comparison.md` (Haiku, qwen3.5-9b default, qwen3.5-9b greedy; all 35 SDS). S1-13 (checkpoint post) done 2026-10-22. S1-14 (prompt versioning) done 2026-10-27: prompts v1-v3, 9-row `results/comparison.md`. S1-15 (validation and repair) done 2026-10-27: one repair attempt per invalid reply, `make repair`, after-repair columns in the comparison. S1-16 (run logging) done 2026-10-27: every result file names its model (with the Ollama digest), prompt version and hash, params and input cap; `tests/test_results.py` checks the committed results. S1-17 (comparison table and one-command run) done 2026-10-27: plain `make run` runs all 9 configurations (2 h, $0.21 on the M4 Pro) and rewrites the tables in `REPORT.md`; `make comparison` rebuilds them without model calls. S1-18 (error analysis) done 2026-10-28: `make errors` lists every golden-set miss; five errors analysed in `REPORT.md`. S1-22 (Haiku 4.5 with default and greedy, decisions 2c and 11b) done 2026-10-28: 15-row comparison, budget guard $10. S1-19 (production choice) done 2026-10-28. S1-20 (final README) done 2026-10-28: Quick start on top, details below; clean-clone run skipped (user's choice). S1-21 (submit) done 2026-10-28: link sent to the teacher. Stage 1 is submitted; next is teacher feedback, then stage 2 when its assignment is published. Decision 2b (one cloud model, Haiku 5.5) and decision 11 (sampling on the local model only) added. Decision 3b (2026-10-21): the local model targets an ordinary laptop (32 GB RAM, CPU only), so 4-12B candidates. Decisions 1-12 are settled.

## Key dates (stage 1)
- 2026-10-24: checkpoint (steps 1-2) in `#ai-engineering-2-flood`
- 2026-10-26: Q&A
- 2026-10-29 23:59: final submission (extended from 2026-10-27; time assumed unchanged)

## Conventions
- Task ID: `S<stage>-<nn>`. Status: `[ ]` todo, `[~]` in progress, `[x]` done and verified.
- Owner: Me (the user), Claude, or Both.
- Every task has a "Done when" line. A task is done only when that line is verifiably true.
- Update the checkbox in the stage file (with date) and keep the status column above current.
- Only known tasks are listed. When a stage starts, the user pastes the assignment, and Claude proposes a task breakdown in that stage's file for the user to approve. Do not invent tasks for stages that have not started.

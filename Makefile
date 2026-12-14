.PHONY: run up load-index serve worker redis bench optimization-report trace-spans test-alerts alert-receiver api-key eval-guardrails api-task run-agent run-rag model-info tool-smoke tool agent memory feedback registry mcp-server mcp-call samples cost eval judge eval-gate answer-errors report-summary calibration-answers calibrate-judge run-extraction repair texts parse clean-corpus ingest compare-embeddings compare-rerankers index search ask retrieval-gold-check dev-questions-check test-set-check agent-tasks-check benefit-check benefit-sheet benefit-run benefit walkthrough eval-agent agent-gate agent-errors agent-samples eval-retrieval eval-refusal section-labels golden-check extract-one metrics comparison errors test lint format

# Stage 4 one-command run (S4-22): checks .env (the OpenRouter key and the `demo` key of
# API_KEYS, [run.service] key) and that Docker answers, runs the guardrail eval (free), starts the
# whole stack with `docker compose up -d --build`, then scripts/service_run.py waits for the API,
# checks the stage 4 guard and the key's day, runs a short benchmark (24 questions one at a time,
# then 5 at once), sends the samples (JSON, stream, a blocked attack, a job, a deferred ticket that
# it confirms) and prints the four signals from /metrics with the run's cost and time. Paid, about
# $0.10 and 10 min once the image and the index exist; the first start builds the index in the
# container (about 20 min; `docker compose logs -f init` shows it). Writes results/run/ only
# (gitignored), never REPORT.md. The stack stays up: `docker compose down` stops it.
# Stage 3: make run-agent. Stage 2: make run-rag. Stage 1: make run-extraction
run:
	uv run python scripts/preflight.py --stage 4
	$(MAKE) eval-guardrails
	docker compose up -d --build
	PYTHONPATH=. uv run python scripts/service_run.py $(if $(API_URL),--url $(API_URL))

# The whole stage 4 service in Docker (S4-11): init (index when stale, registry, index copied
# into Qdrant), qdrant, redis, api on http://127.0.0.1:8000 and worker. Needs OPENROUTER_API_KEY
# and API_KEYS in .env. The first start builds the index in the container (README "Run with
# Docker"). Plain `docker compose up --build` does the same.
up:
	docker compose up --build

# Copy the local index (`make index`) into a Qdrant server (S4-11, decision 34); free. Skips a
# collection that already holds this build, then runs one search through the server.
# make load-index [URL=http://localhost:6333] (default: QDRANT_URL, else [index] url)
load-index:
	uv run python scripts/load_index.py $(if $(URL),--url $(URL))

# The stage 4 service on the host (S4-05): the FastAPI app on http://127.0.0.1:$(PORT) (default
# 8000). Needs API_KEYS in .env (`make api-key`) and a Redis (S4-07: sessions, memory, pending
# actions; `make redis`). It searches the local index, which one process at a time can open, so
# on the host it runs in turns with `make worker`; `make up` runs both at once (S4-11).
# POST /v1/ask is paid (one agent request each) and stops at the [api] stop_at_usd guard.
# Logs are JSON lines with the request's trace ID (S4-16, logging.json).
serve:
	uv run uvicorn factory_docs.service.app:create_app --factory --host 127.0.0.1 --port $(or $(PORT),8000) --log-config logging.json

# The background job worker (S4-10, decision 35): answers the jobs queued with POST /v1/jobs, one
# at a time, each question as /v1/ask answers it (paid; the same budgets and the stage 4 guard).
# Needs Redis (`make redis`) and the index. On the host the local index can be open in one
# process only: stop `make serve` first (they run in turns; `make up` has no such limit). Ctrl-C stops it
# after the current question; a second Ctrl-C stops at once. Either way the job goes back on
# the queue.
worker:
	uv run python -m factory_docs.worker

# Unit tests of the alert rules (S4-18): monitoring/alerts.test.yml through promtool, in the
# Prometheus image that compose runs, as the CI docker job does. Free; needs Docker running.
test-alerts:
	docker run --rm -v "$(CURDIR)/monitoring:/m:ro" -w /m --entrypoint promtool prom/prometheus:v3.17.0 test rules alerts.test.yml

# The local alert receiver on the host (S4-18): Alertmanager's webhook target, one JSON line per
# alert on stdout and the payloads in results/alerts/alerts.jsonl. `make up` runs it in compose.
alert-receiver:
	uv run python -m factory_docs.alert_receiver

# A local Redis for `make serve` and `make worker` on the host (S4-07): a throwaway container on
# port 6379, removed when stopped (`docker stop factory-redis`). Needs Docker running. `make up`
# has its own Redis (S4-11).
redis:
	docker run -d --rm --name factory-redis -p 127.0.0.1:6379:6379 redis:7-alpine

# Benchmark of the running service (S4-20; scripts/bench.py, evals/bench.py); paid, about
# $0.3-0.7 and 20-25 min for the default 93 requests, under the stage 4 guard. Start the service
# first (`make up`), then restart the API so the first request is cold (`docker compose restart
# api`; WARM_OK=1 skips the cold request). The key: API_KEY, else the `bench` entry of API_KEYS
# in .env (`make api-key NAME=bench`). Writes evals/results/bench/<UTC time>.json and the
# Benchmark and Cost sections of REPORT.md. `make bench REPORT=1 [RUN=<file>]` rebuilds those
# sections from a saved run (free, no request).
# make bench [RUNS=3] [CONCURRENCY=20] [API_URL=http://127.0.0.1:8000] [WARM_OK=1]
bench:
	PYTHONPATH=. uv run python scripts/bench.py $(if $(REPORT),--report $(if $(RUN),--run $(RUN)),$(if $(RUNS),--runs $(RUNS)) $(if $(CONCURRENCY),--concurrency $(CONCURRENCY)) $(if $(API_URL),--url $(API_URL)) $(if $(WARM_OK),--warm-ok))

# The "Optimization: before and after" section of REPORT.md (S4-21) from the runs that
# evals/optimization.toml names, with both gates checked on each side. Free, no model call.
optimization-report:
	PYTHONPATH=. uv run python scripts/optimization_report.py

# The spans of a saved service trace as a waterfall (S4-16): make trace-spans TRACE=<trace id or
# file>. The trace ID is the reply's X-Trace-Id. Free, no model call.
trace-spans:
	uv run python scripts/trace_spans.py "$(TRACE)"

# Prompt-injection guardrail eval (S4-13): evals/guardrail_cases.toml through the rules in
# factory_docs.guardrails, plus the document check over every corpus chunk. Free, no model call.
# Prints the rates and writes evals/results/guardrails.md; exits 1 on a wrong result.
eval-guardrails:
	PYTHONPATH=. uv run python scripts/eval_guardrails.py

# One stage 3 task through the running service, scored with the stage 3 scorers (S4-13); paid.
# Needs `make serve` (and `make redis`) and API_KEY in the environment: make api-task TASK=A23
api-task:
	PYTHONPATH=. uv run python scripts/api_task.py $(or $(TASK),A23) $(if $(API_URL),--url $(API_URL))

# Print a new API key entry for .env: make api-key NAME=demo (S4-05; free, writes nothing)
api-key:
	uv run python scripts/api_key.py --name "$(or $(NAME),demo)"

# Stage 3 one-command run (S3-15; was `make run` until S4-01): checks the key and the stage 3
# budget, rebuilds the corpus files (no diff: every step is deterministic), the index only when
# stale and the SDS registry, checks the task set, runs it RUNS times (3 by default; paid, about
# 15 min), answers the [run] agent_samples as sample dialogs (starting our MCP server like
# `make agent`), then rebuilds evals/results/agent/eval.md and the metrics section of
# docs/reports/stage-3.md from the new run and prints its metrics, the cost per 1000 requests
# among them. No eval gate: it fails only when a step cannot finish. Each step is a target of its
# own below. Stage 2: make run-rag. Stage 1: make run-extraction
run-agent:
	uv run python scripts/preflight.py --stage 3
	$(MAKE) parse clean-corpus ingest
	uv run python scripts/build_index.py --if-stale
	$(MAKE) registry
	$(MAKE) agent-tasks-check
	$(MAKE) eval-agent
	$(MAKE) agent-samples
	$(MAKE) eval-agent REPORT=1

# Stage 2 one-command run (S2-15; was `make run` until S3-01): checks the key and budget, rebuilds
# the corpus files (no diff: every step is deterministic), the index only when stale, runs the
# checks and evals, then answers the sample questions and prints the cost per 1000 questions; it
# fails at the end when an eval is below its [eval_gate] threshold (S2-20; CI runs this target).
# Each step is a target of its own below. Stage 1: make run-extraction
run-rag:
	uv run python scripts/preflight.py
	$(MAKE) parse clean-corpus ingest
	uv run python scripts/build_index.py --if-stale
	$(MAKE) retrieval-gold-check dev-questions-check test-set-check section-labels
	$(MAKE) eval-retrieval eval-refusal eval
	$(MAKE) samples
	$(MAKE) cost
	$(MAKE) report-summary
	$(MAKE) eval-gate

# Tool support, context length and price of an OpenRouter model on GET /api/v1/models; free (S3-02)
model-info:
	uv run python scripts/model_info.py --model $(or $(MODEL),haiku-5.5)

# Live tool-calling smoke test: one tool call, then a text answer; 2 paid calls (S3-02).
# STREAM=1: the same on the async client with streamed replies and the time to first token (S4-03)
tool-smoke:
	uv run python scripts/tool_smoke.py --model $(or $(MODEL),haiku-5.5) $(if $(STREAM),--stream)

# Run one agent tool through the registry on the real index, no model call (S3-03):
# make tool NAME=search_corpus ARGS='{"query": "flash point"}' [PRETTY=1] [FAULTS=503,schema],
# or make tool SPECS=1. FAULTS injects tool faults (S3-05): timeout, lost, 429, 503, schema, each with
# an optional :n (fail only the first n attempts).
# remember_fact (S3-11) checks its value against USER_MESSAGE="..." and writes to MEMORY_DIR.
tool:
	uv run python scripts/run_tool.py $(if $(filter 1,$(SPECS)),--specs,--name "$(NAME)" --args '$(ARGS)') \
		$(if $(filter 1,$(PRETTY)),--pretty) $(if $(FAULTS),--faults $(FAULTS)) \
		$(if $(CONFIRM),--confirm $(CONFIRM)) $(if $(REQUEST_ID),--request-id "$(REQUEST_ID)") \
		$(if $(OUTBOX),--outbox "$(OUTBOX)") $(if $(USER_MESSAGE),--user-message "$(USER_MESSAGE)") \
		$(if $(MEMORY_DIR),--memory-dir "$(MEMORY_DIR)")

# Ask the agent one question with the corpus tools, request limits and a trace (S3-04); paid.
# make agent Q="..." [MAX_STEPS=n] [MAX_TOKENS=n] [MAX_USD=x] [TIMEOUT=s] [FAULTS=...]
# [CONFIRM=ask|yes|no] [REQUEST_ID=...]: the review ticket policy and idempotency key (S3-06)
# [GROUPS=public,ehs]: the caller's access groups (S3-08); the agent starts our MCP server (the
# SDS registry, `make registry` first) with them, and the corpus tools hide the other groups' SDS
# [SESSION=name]: continue a dialog (S3-11); [HISTORY_MAX_TOKENS=n]: its history cap for this
# request; [MEMORY_DIR=path]: another memory dir than [memory] dir (long-term facts and sessions)
agent:
	uv run python scripts/agent.py "$(Q)" $(if $(MAX_STEPS),--max-steps $(MAX_STEPS)) \
		$(if $(MAX_TOKENS),--max-tokens $(MAX_TOKENS)) $(if $(MAX_USD),--max-usd $(MAX_USD)) \
		$(if $(TIMEOUT),--timeout $(TIMEOUT)) $(if $(FAULTS),--faults $(FAULTS)) \
		$(if $(CONFIRM),--confirm $(CONFIRM)) $(if $(REQUEST_ID),--request-id "$(REQUEST_ID)") \
		$(if $(GROUPS),--groups $(GROUPS)) $(if $(SESSION),--session "$(SESSION)") \
		$(if $(HISTORY_MAX_TOKENS),--history-max-tokens $(HISTORY_MAX_TOKENS)) \
		$(if $(MEMORY_DIR),--memory-dir "$(MEMORY_DIR)")

# What the agent remembers (S3-11): long-term facts, and with SESSION=name one dialog; free.
# make memory [SESSION=name] [MEMORY_DIR=path]
memory:
	uv run python scripts/memory.py $(if $(SESSION),--session "$(SESSION)") \
		$(if $(MEMORY_DIR),--memory-dir "$(MEMORY_DIR)")

# Rate an earlier answer, and correct it (S3-12); free. A down rating is stored as a correction
# in long-term memory, and the agent sees it on later requests; every rating is logged.
# make feedback (SESSION=name [TURN=n] | TRACE=path) RATING=up|down [CORRECTION="..."] [MEMORY_DIR=path]
feedback:
	uv run python scripts/feedback.py $(if $(SESSION),--session "$(SESSION)") \
		$(if $(TURN),--turn $(TURN)) $(if $(TRACE),--trace "$(TRACE)") --rating "$(RATING)" \
		$(if $(CORRECTION),--correction "$(CORRECTION)") \
		$(if $(MEMORY_DIR),--memory-dir "$(MEMORY_DIR)")

# Our MCP server, the SDS registry (S3-07, decision 23); all free, no model calls.
# make registry: build the read-only SQLite file from the stage 1 production run ([registry]).
# make mcp-server [GROUPS=public,ehs]: run the server over stdio (an MCP client starts it so).
# make mcp-call NAME=lookup_product ARGS='{"name": "stickstoff"}' [GROUPS=...] [PRETTY=1], or
# make mcp-call LIST=1: start the server as a client does and make one call.
registry:
	uv run python scripts/build_registry.py

mcp-server:
	uv run python -m factory_docs.registry_server $(if $(GROUPS),--groups $(GROUPS))

mcp-call:
	uv run python scripts/mcp_call.py $(if $(filter 1,$(LIST)),--list,--name "$(NAME)" --args '$(ARGS)') \
		$(if $(GROUPS),--groups $(GROUPS)) $(if $(filter 1,$(PRETTY)),--pretty)

# Answer the [run] sample_questions of config.toml like `make ask` and print them (S2-15)
samples:
	uv run python scripts/sample_answers.py

# Cost per 1000 questions from evals/results/refusal.json, no model calls; writes
# evals/results/cost.md and the cost section of docs/reports/stage-2.md (S2-15)
cost:
	uv run python scripts/cost_report.py
	$(MAKE) report-summary

MODEL ?=
SAMPLING ?=
DOCS ?=
PROMPT ?=
SAMPLING_ARG = $(if $(SAMPLING),--sampling $(SAMPLING))
PROMPT_ARG = $(if $(PROMPT),--prompt-version $(PROMPT))
DOCS_ARG = $(if $(DOCS),--docs $(DOCS))
# Plain `make run-extraction` (S1-17): every configuration in [comparison] in config.toml, then the
# tables in docs/reports/stage-1.md; DOCS limits the documents. MODEL, SAMPLING or PROMPT: one run.
run-extraction:
ifeq ($(MODEL)$(SAMPLING)$(PROMPT),)
	uv run python -m factory_docs --all $(DOCS_ARG)
else
	uv run python -m factory_docs --model $(or $(MODEL),haiku-5.5) $(SAMPLING_ARG) $(PROMPT_ARG) \
		$(DOCS_ARG)
endif

# One repair attempt for each invalid reply of a saved run (S1-15): make repair RUN=<run_id>
RUN ?=
repair:
	uv run python -m factory_docs --repair $(RUN)

texts:
	uv run python scripts/extract_texts.py

# Parse every in-scope document into data/parsed/<id>.json and write parse_report.csv (S2-03)
parse:
	uv run python scripts/parse_corpus.py

# Clean data/parsed/ into data/cleaned/ and report what was removed per document (S2-04)
clean-corpus:
	uv run python scripts/clean_corpus.py

# Chunk data/cleaned/ two ways (structure-aware and fixed-size) into data/chunks/ (S2-05)
ingest:
	uv run python scripts/ingest.py

# Compare the multilingual FastEmbed models in config.toml on size, speed and truncation (S2-06)
compare-embeddings:
	uv run python scripts/compare_embeddings.py

# Compare the multilingual FastEmbed cross-encoders in config.toml on size and speed (S2-08)
compare-rerankers:
	uv run python scripts/compare_rerankers.py

# Embed the chunk files and rebuild the Qdrant index in data/index/qdrant/ (S2-06)
index:
	uv run python scripts/build_index.py

# Search: make search Q="..." [COLLECTION=structure|fixed] [K=5] [MODE=vector|bm25|hybrid]
#   [RERANK=1|0] [TYPE=sds] [DOC_LANG=uk] [SINCE=2024-01-01] [UNTIL=2025-12-31] [LATEST=1]
# Without MODE or RERANK, [search] in config.toml applies (hybrid, reranked since S2-10). TYPE and
# DOC_LANG take a comma-separated list. DOC_LANG, because LANG is the shell's locale variable.
Q ?=
COLLECTION ?= structure
K ?= 5
MODE ?=
RERANK ?=
TYPE ?=
DOC_LANG ?=
SINCE ?=
UNTIL ?=
LATEST ?=
search:
	uv run python scripts/search.py "$(Q)" --collection $(COLLECTION) --k $(K) $(if $(MODE),--mode $(MODE)) \
		$(if $(filter 1,$(RERANK)),--rerank) $(if $(filter 0,$(RERANK)),--no-rerank) \
		$(if $(TYPE),--doc-type $(TYPE)) $(if $(DOC_LANG),--language $(DOC_LANG)) \
		$(if $(SINCE),--since $(SINCE)) $(if $(UNTIL),--until $(UNTIL)) \
		$(if $(filter 1,$(LATEST)),--latest-only)

# Answer a question with checked citations: make ask Q="..." [COLLECTION=] [TYPE=] [DOC_LANG=]
#   [SINCE=] [UNTIL=] [LATEST=1]. Search, budget and model come from [search] and [answer] in
# config.toml; the record goes to results/answers/ (gitignored) (S2-13)
ask:
	uv run python scripts/ask.py "$(Q)" $(if $(filter-out structure,$(COLLECTION)),--collection $(COLLECTION)) \
		$(if $(TYPE),--doc-type $(TYPE)) $(if $(DOC_LANG),--language $(DOC_LANG)) \
		$(if $(SINCE),--since $(SINCE)) $(if $(UNTIL),--until $(UNTIL)) \
		$(if $(filter 1,$(LATEST)),--latest-only)

# Check evals/retrieval_gold.toml: every quote is in its document, on its page, and in a chunk
# of every collection (S2-09)
retrieval-gold-check:
	uv run python scripts/check_retrieval_gold.py

# Check evals/dev_questions.toml: kinds and evidence match, no gold-set question repeated, every
# quote in its document, on its page, and in a chunk of every collection (S2-14)
dev-questions-check:
	uv run python scripts/check_dev_questions.py

# Benefit questions (S5-02): labels grounded in the corpus, held out from the other eval sets;
# prints no labels. Free, no model call.
benefit-check:
	uv run python scripts/check_benefit_set.py

# The timing sheet for the manual baseline (S5-02): questions and rules only, no answers. Free.
benefit-sheet:
	uv run python scripts/benefit_sheet.py

# The service side of the benefit comparison (S5-02): the 10 benefit questions, [benefit] runs
# times one at a time, to the running service (`docker compose up`); paid (about $0.003 each).
# Writes evals/results/benefit/<run>.json and the REPORT.md "Benefit" section.
benefit-run:
	PYTHONPATH=. uv run python scripts/benefit.py --run $(if $(API_URL),--url $(API_URL)) $(if $(RUNS),--runs $(RUNS)) $(if $(KEY),--key $(KEY))

# Score the person (evals/manual_baseline.toml) and the newest benefit run (or RUN=<file>) with
# the same rules, and rewrite the REPORT.md "Benefit" section (S5-02). Free, no request.
benefit:
	PYTHONPATH=. uv run python scripts/benefit.py $(if $(RUN),--run-file $(RUN))

# One request through every layer (S5-05): one question (with a made-up email) to the running
# stack on the stream route, the same question again (a cache hit), a background job, and a
# throwaway second API container with MODEL_FAULTS so the fallback model answers. Paid (about
# $0.01). Writes [walkthrough] out_dir/<run>/: run.json and the traces, which `make trace-spans
# TRACE=<file>` prints. The README section "One request through every layer" quotes it.
walkthrough:
	PYTHONPATH=. uv run python scripts/walkthrough.py $(if $(API_URL),--url $(API_URL))

# Check evals/test_set.toml: fields match each category, no dev or gold question repeated, at
# least 20 questions in all four categories, every label grounded in the corpus (S2-16)
test-set-check:
	uv run python scripts/check_test_set.py

# Check evals/agent_tasks.toml: fields match each category, at least 15 tasks with every category
# and fault kind, every label grounded in the corpus and the registry; free, no model call (S3-13)
agent-tasks-check:
	uv run python scripts/check_agent_tasks.py

# Run the agent task set N times and score it (S3-14); paid, under the stage 3 guard. Writes
# evals/results/agent/runs/<UTC time>/ (run.json and the traces), evals/results/agent/eval.md and
# the metrics section of docs/reports/stage-3.md.
# make eval-agent [RUNS=3] [TASKS=A01,A05]: TASKS runs only those (saved, not used for eval.md).
# make eval-agent RUNS=1 MODEL=gpt-6-luna: the task set on another model (S4-15: the fallback's
# quality); saved, written to evals/results/agent/fallback.md only, never gated.
# make eval-agent REPORT=1 [RUN=evals/results/agent/runs/<time>]: rebuild eval.md, no model call.
eval-agent:
	PYTHONPATH=. uv run python scripts/eval_agent.py $(if $(filter 1,$(REPORT)),--report $(if $(RUN),--run $(RUN)),\
		$(if $(RUNS),--runs $(RUNS)) $(if $(TASKS),--tasks $(TASKS)) $(if $(MODEL),--model $(MODEL)))

# Fail when the newest run of every task in evals/results/agent/runs/ is below a threshold in
# config.toml [agent_gate]; no model calls (S4-02). The run must be complete and from the
# checked-out commit; RUN=<run folder> checks that run instead:
# make agent-gate RUN=evals/results/agent/runs/<time>
agent-gate:
	PYTHONPATH=. uv run python scripts/agent_gate.py $(if $(RUN),--run $(RUN))

# Every failed task run of an agent task-set run, for the failure analysis in the stage 3 report
# (docs/reports/stage-3.md); no model
# calls, no files written (S3-16). RUN=evals/results/agent/runs/<time> (default: the newest complete run)
agent-errors:
	PYTHONPATH=. uv run python scripts/agent_errors.py $(if $(RUN),--run $(RUN))

# The [run] agent_samples tasks as sample dialogs, printed like `make agent` (S3-15); paid, under
# the stage 3 guard. Each in a fresh memory store; traces in results/agent/samples/ (gitignored).
agent-samples:
	PYTHONPATH=. uv run python scripts/agent_samples.py

# Recall@k and MRR of every setup in [retrieval_eval] on both chunkings, for the retrieval gold
# set; writes evals/results/ and the retrieval section of docs/reports/stage-2.md (S2-10)
eval-retrieval:
	uv run python scripts/eval_retrieval.py
	$(MAKE) report-summary

# "I don't know" on evals/dev_questions.toml: every [refusal_eval] prompt version with the score
# gate off, the gate threshold by the rule in docs/METRICS.md; writes evals/results/refusal.*
# and the refusal section of docs/reports/stage-2.md. Calls the [answer] model, under its budget guard (S2-14)
eval-refusal:
	uv run python scripts/eval_refusal.py

# Answer evals/test_set.toml like `make ask` (score gate on), score the answers with the S2-17
# scorers and judge each one for quality and faithfulness with [judge]; writes a new
# evals/results/runs/<UTC time>.json, evals/results/eval.md and the answer section of docs/reports/stage-2.md.
# Calls the [answer] and [judge] models, under the stage 2 budget guard (S2-18)
eval:
	PYTHONPATH=. uv run python scripts/eval_answers.py
	$(MAKE) report-summary

# Only the judges, on the answers of a saved run: make judge RUN=evals/results/runs/<time>.json
# (a new run file names the run its answers come from; S2-18)
judge:
	PYTHONPATH=. uv run python scripts/eval_answers.py --judge $(RUN)
	$(MAKE) report-summary

# Fail when the retrieval results or the latest test-set run are below a threshold in
# config.toml [eval_gate]; no model calls (S2-20). The latest run must be from the checked-out
# commit; RUN=<run file> checks that run instead: make eval-gate RUN=evals/results/runs/<time>.json
eval-gate:
	PYTHONPATH=. uv run python scripts/eval_gate.py $(if $(RUN),--run $(RUN))

# "Results at a glance" at the top of docs/reports/stage-2.md, copied from the saved results; no model calls
# (S2-21). Runs after every target that rewrites a section it copies from.
report-summary:
	PYTHONPATH=. uv run python scripts/report_summary.py

# Every test-set error of a run, for the error analysis in docs/reports/stage-2.md; no model calls, no files
# written (S2-21). RUN=<run file> (default: the latest), GATE_OFF=<answers> (default: the S2-19
# calibration answers, the same questions with the score gate off)
GATE_OFF ?=
answer-errors:
	PYTHONPATH=. uv run python scripts/answer_errors.py $(if $(RUN),--run $(RUN)) \
		$(if $(GATE_OFF),--gate-off $(GATE_OFF))

# Judge calibration, step 1 (S2-19): answer the test set like `make ask` with the score gate off
# and save the answers with no judge call; writes evals/results/calibration/answers.json, the
# blind grading sheet evals/results/calibration/sheet.md and evals/judge_grades.toml to fill in.
# Calls the [answer] model, under the stage 2 budget guard. Refuses to overwrite saved answers.
calibration-answers:
	PYTHONPATH=. uv run python scripts/calibrate_judge.py --answers

# Judge calibration, step 2 (S2-19): once every answer in evals/judge_grades.toml has a hand
# grade, run the quality judge 3 times per saved answer and report the agreement; writes
# evals/results/calibration.json, calibration.md and the calibration section of docs/reports/stage-2.md.
# `PYTHONPATH=. uv run python scripts/calibrate_judge.py --report` rebuilds them without models.
calibrate-judge:
	PYTHONPATH=. uv run python scripts/calibrate_judge.py
	$(MAKE) report-summary

# Do chunk section labels name the section of their text? Gold set and whole corpus, no models;
# writes evals/results/section_labels.md and the chunking table in README.md (S2-12)
section-labels:
	uv run python scripts/section_labels.py

golden-check:
	uv run python scripts/check_golden.py

DOC ?= D001
extract-one:
	uv run python scripts/extract_one.py --doc $(DOC) --model $(or $(MODEL),haiku-5.5) $(SAMPLING_ARG) $(PROMPT_ARG)

RUNS ?=
metrics:
	uv run python scripts/metrics.py $(RUNS)

# Rewrite the comparison tables in docs/reports/stage-1.md from saved runs, no model calls (S1-17)
comparison:
	uv run python scripts/metrics.py --report

# Every golden-set miss of the comparison runs, for the stage 1 error analysis (S1-18)
errors:
	uv run python scripts/errors.py

test:
	uv run pytest

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .
	uv run ruff check --fix .

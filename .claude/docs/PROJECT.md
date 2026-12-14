# Project: Industrial Documentation AI Assistant (working title)

> Source of truth for WHAT we are building and WHY. Task-level work lives in `docs/roadmap/`.
> Last updated: 2026-12-14

## 1. Summary
A portfolio-grade AI system built incrementally over an 8-week AI engineering course. It turns open industrial documentation (equipment manuals, safety data sheets, material certificates, technical reports) into structured data, then grows into a cited question-answering system (RAG), an agent that performs multi-step checks with tools, and finally a production-style service (API, security, monitoring, cost tracking).

It is a real portfolio project, not a set of separate homework tasks. Each course assignment is a stage of this one system.

## 2. The problem
In manufacturing, knowledge is scattered across thousands of documents: equipment manuals, raw-material certificates, safety data sheets, process instructions. Finding one parameter ("max operating temperature of pump X", "flash point of solvent Y") means digging through folders and long PDFs. An assistant that extracts, indexes and answers with exact citations saves that time. The cost of a wrong answer is high (safety, quality), so the system must cite sources and say "I don't know" when the documents do not answer.

## 3. Scope and honesty about data
- Real factory documentation is closed. This project uses ONLY open, publicly available documents as stand-ins. State this plainly in the README.
- Audience: global. Multilingual by design (English first). Every document records its language.
- Documents may be PDFs, scans or plain text. Stage 1 works from extracted text.
- Corpus: stage 1 uses only safety data sheets (SDS), which are public, plentiful, and follow a standard 16-section format worldwide (GHS). The other document types (manuals, datasheets, certificates, declarations, hazard notices, product specifications) are kept for stage 2 RAG. See decision 10.

## 4. The four stages (from the course)
1. Structured extraction: raw documents to validated JSON against a schema; compare a paid cloud model with a local model.
2. RAG: document search and answer generation with source citations, plus quality testing.
3. Agent: autonomous multi-step tasks using tools.
4. Service: API, security, monitoring, cost tracking.

Then the course project (our stage 5, 50 points + 1): the same system graded as one product. It looks at the business case, the README, the system working as one piece, and a pitch or defence. It adds no new technique.

Each stage builds on the previous one. Do not design later stages in detail until they start, but avoid choices that block them (section 5).

## 5. Design constraints that carry across stages
- One shared model interface, so cloud and local models are interchangeable.
- Every document has a stable ID and a manifest entry (source URL, license, language, type).
- Preserve page/section boundaries when extracting text, so stage 2 can cite them.
- Every run is logged (model, prompt version, sampling params) and stored in `results/`, so numbers are reproducible. This also becomes the basis for stage 4 cost tracking.
- Everything runs from a fresh clone with one command.

## 6. Decisions made
- Domain: manufacturing / industrial documentation.
- Public documents only.
- Global audience, multilingual from the start.
- Corpus (decision 1, 2026-10-19; narrowed for stage 1 by decision 10): SDS as backbone plus product specifications, product safety sheets, hazard notices, datasheets and process reference documents; EN, DE, UA, FR and IT. Listed in `data/manifest.csv`.
- Cloud access (decision 2a, 2026-10-19): OpenRouter, an OpenAI-compatible gateway to many models, so the cloud model can be swapped and compared by changing one config value. Key in `.env` as `OPENROUTER_API_KEY`. Which concrete cloud model(s) to use is still open (section 7, row 2).
- Second cloud model (decision 2c, 2026-10-28, amends 2b; S1-22): on the teacher's suggestion, `anthropic/claude-haiku-4.5` ($1.00 / $5.00 per 1M tokens, checked on `GET /api/v1/models` 2026-10-28) is added next to Haiku 5.5, because it accepts sampling parameters. It runs with `default` and `greedy` on prompts v1-v3, on all 35 SDS, and is part of plain `make run` (user's choice: option B; Sonnet 5.5 dropped for cost). Claude 4+ models reject temperature and top_p in one request, so only temperature is sent (`docs/ISSUES.md` I-003). The 9 earlier runs stay as they are. Budget guard raised from $4 to $10 (user, 2026-10-28; the user tops up OpenRouter credit as needed).
- Cloud model (decision 2b, 2026-10-21, replaces decision 2): one cloud model, `anthropic/claude-haiku-5.5` on OpenRouter ($0.10 in / $0.50 out per 1M tokens under 100k prompt tokens, checked on `GET /api/v1/models` 2026-10-21), with `reasoning_effort = "none"`; the course asks for only one provider model. Confirmed in S1-07 with live structured-output calls on D001 and D003 (both schema-valid, served by Azure). Superseded decision 2 follows.
- Cloud models (decision 2, 2026-10-19, superseded by 2b): one mid-tier Anthropic model (`anthropic/claude-sonnet-5.5`, about $2 in / $10 out per 1M tokens on OpenRouter) and one mid-tier OpenAI model (Sol tier, e.g. `openai/gpt-6.1-sol`, similar price). Prices and slugs come from third-party pages and OpenRouter listings; verify on openrouter.ai/models and with a one-document structured-output test before relying on them.
- Local model (decision 3b, 2026-10-21, replaces decision 3): the local model must run on an ordinary developer laptop, defined as 32 GB RAM, Intel i7 class CPU, no discrete GPU (CPU-only inference). So models are about 4-12B parameters at q4_K_M, not 24-35B. Candidates (sizes checked on ollama.com/library 2026-10-21): `gemma4:e4b` (6.6 GB, 128K context), `gemma4:12b` (8.0 GB, 256K context), `qwen3.5:9b` (6.6 GB, 256K context, thinking model: thinking must be off). Measurements run on the M4 Pro Mac, and REPORT.md states this. The default tags resolve to nvfp4 builds on Ollama's MLX runner; the user chose to keep them, not pull q4_K_M builds. CPU-only timing was dropped: the MLX runner ignores `num_gpu = 0`, and the user chose not to download a llama.cpp build for it. So laptop speed is not measured (`docs/ISSUES.md` I-004). `num_ctx` is set explicitly per model and logged. A prompt that does not fit `num_ctx` with `num_predict` is recorded as `error` (I-004).
  - **Chosen 2026-10-21 (S1-09 bake-off on D001 en, D007 uk, D033 de):** `qwen3.5:9b`, config key `qwen3.5-9b`, with `num_ctx = 65536`, `num_predict = 4000` and thinking off. Results (`scripts/compare_golden.py`, exact field match):
    - qwen3.5-9b: 3/3 valid, 24/27 fields, 17-41 s per document on the M4 Pro GPU, 9.1 GB. It was the only candidate valid on the Ukrainian document.
    - gemma4-12b: 2/3 valid, 17/27 fields, 28-57 s.
    - gemma4-e4b: 2/3 valid, 14/27 fields, 7-21 s.
    - The signal is rough: n = 3 at the default temperature 1.0.
    - The bake-off run folders were removed from `results/runs/` in S1-12 (2026-10-22, user's choice: partial runs); they stay in git history (added in e14bea1).
  - **Input cap unchanged** (`max_input_tokens = 20000`; the user agreed 2026-10-21). D003, the longest prompt, took 88 s locally (30.6k qwen tokens, valid), and there is no laptop timing to justify a lower cap that would force a cloud re-run.

  Superseded decision 3 follows.
- Local model (decision 3, 2026-10-19, superseded by 3b): Ollama on a MacBook with Apple M4 Pro, 48 GB RAM. Candidates: `gemma4:26b` (about 18 GB, multilingual, has vision), `mistral-small:24b` (about 14 GB, JSON output), `qwen3.6:35b` (about 22 GB). Pick one by a quick bake-off on 3 documents (one Ukrainian, one German) in S1-09.
- Repo (decision 4, 2026-10-19): name `factory-docs-assistant`; intended public portfolio repo.
- CI (decision 5, updated 2026-11-18): deferred until stage 1 was submitted. Stage 2 requires it: GitHub Actions runs the evals on every push and pull request (S2-20); see decision 20.
- Python tooling (decision 6, 2026-10-19): uv (project and dependencies), ruff (lint and format), pytest (tests). Plain `make` targets wrap them.
- Corpus in the repo (decision 9, 2026-10-19): the downloaded PDFs are committed in `data/raw/` together with `data/manifest.csv` (no download script needed), so the reviewer can run the app on exactly these documents from a fresh clone. All documents are publicly available online; source URL and license/terms of each are recorded in the manifest. The user accepted the risk that some terms are unchecked.
- Golden set (decision 8, 2026-10-19; revised by decision 10): originally D001, D002, D006, D012, D015, D018, D025, D033, D041, D042. Only D001, D002, D006 and D033 are SDS and stay. Decision 8b (2026-10-20): the user picked D003, D007, D008, D010, D034, D038 as replacements, so the golden set is D001, D002, D003, D006, D007, D008, D010, D033, D034, D038 (en, sv, pl, uk, de). Labeled by the user by hand.
- Stage 1 = SDS only (decision 10, 2026-10-20, on the teacher's advice that the other document types are hard to read): stage 1 uses only the 15 SDS in the corpus (D001, D002, D003, D006, D007, D008, D010, D032-D039; languages en, sv, pl, uk, de). All other documents move to stage 2 (RAG). The user first chose to proceed with these 15, below the course minimum of 30 texts. Decision 10b (2026-10-20): the user decided to close the gap; 20 more public SDS were added (D046-D065; 13 en incl. 3 US-format, 2 fr, 2 nl, 2 es, 1 it), so stage 1 has 35 SDS (`docs/ISSUES.md` I-002, resolved). The extraction schema can be SDS-specific.
- Extraction schema (decision 7, 2026-10-20, after a survey of the 15 SDS texts): Pydantic models in `src/factory_docs/schema.py`. Fields: product_name, language, signal_word (enum danger/warning/none), physical_state (enum solid/liquid/gas), components (list of {name, cas_number, concentration}), hazard_statements (list of {code, text}), flash_point, un_number, revision_date. Concentration and flash point share `ValueRange {min, max, unit}` with a unit enum (percent, celsius); `<` vs `≤` is dropped. Every field is required and "not stated" / "not applicable" are both `null` (compatible with strict structured output). Text stays in the document's language. One revision_date (print dates ignored). components = section 3 table only; hazard_statements = the product's own section 2 classification only. storage_conditions dropped (free text, hard to score). Labeling rules added in S1-05 (2026-10-20): product_name is the trade name; cas_number is the main CAS number only, alternative CAS numbers are ignored (D006); EUH statements from section 2 count as hazard_statements.
- Sampling comparison (decision 11b, 2026-10-28, amends 11; S1-22): sampling is compared on qwen3.5-9b and on Haiku 4.5 (decision 2c), with the same `[sampling.*]` tables; Haiku 4.5 gets only their temperature (1.0 / 0.0). Haiku 5.5 still takes none.
- Sampling comparison (decision 11, 2026-10-21): the S1-10 comparison of at least 2 sampling configurations runs on the local model only, because the OpenRouter cloud models do not accept temperature or top_p (`docs/ISSUES.md` I-003). The cloud model runs with fixed settings. Configurations (S1-10, 2026-10-21): named `[sampling.*]` tables in `config.toml`, `default` (temperature 1.0, top_p 0.95, the qwen3.5:9b Modelfile values the S1-09 bake-off ran at) and `greedy` (0.0, 1.0). No seed, so run-to-run variance at temperature 1.0 is not controlled. Other Modelfile options (top_k 20, presence_penalty 1.5) stay at the model's defaults.
- Metric rules (decision 12, 2026-10-21, S1-11): written in `docs/METRICS.md` (committed; this file is not). Normalized exact match for strings (NFKC, casefold, punctuation and symbols to spaces, whitespace collapsed), exact for enums/codes/dates, ±0.5 °C and ±0.01 % for ranges, lists as sets (headline binary, item F1 in the per-field table), hazard statements match on code AND text (user's choice), a failed document misses all 9 fields, latency p50/p95 by nearest rank, cost from tokens x price in `config.toml`. Changed in S1-12 (2026-10-21, user's choice): a local call counts as cached only when at least half of its prompt tokens were cached, since the shared system-prompt prefix alone saves almost no time.
- Search stack (decision 13, 2026-11-18, user's choice): Qdrant in local mode + FastEmbed. Embeddings and reranking run inside the Python process, with no server and no per-call cost, and work the same locally and in GitHub Actions. The concrete models are picked in S2-06 and S2-08.
  - **Embedding model (S2-06, 2026-11-19, user's choice):** `google/embeddinggemma-300m` (768 dimensions, 1.26 GB, 2048-token limit, Gemma Terms of Use), config key `embeddinggemma`, with prefixes `task: search result | query: ` and `title: none | text: ` (FastEmbed adds none itself). `make compare-embeddings` measured 6 multilingual FastEmbed 0.9.1 models on all 2433 structure chunks (`data/index/embedding_comparison.md`). EmbeddingGemma is the only one with no chunk over its token limit that is also fast: 202 s, against e5-large 417 s (5 % of chunks over its 512-token limit, 9 % in uk) and qwen3-0.6b-q 760 s (12.6 GB RAM). Its uk and de smoke-query top 5 are as sensible as e5-large's. Rejected: MiniLM-L12 (84 % of chunks over its 128-token limit), mpnet-base and potion-128m (off-topic German top 5), jina-embeddings-v3 (CC BY-NC 4.0, not measured). Measured on the M4 Pro CPU only.
  - **Hybrid search (S2-07, 2026-11-20, user's choices: chunk text only, own tokenizer):** BM25 reads the chunk text only, like the vectors, so S2-10 compares the retrievers on the same input. The tokenizer is ours and language-neutral (NFKC, casefold, Unicode word runs, codes kept whole, no stemming or stopwords; standard library only), because FastEmbed's Bm25 needs one stemmer language per model and splits CAS numbers. BM25 weights are a Qdrant sparse vector `bm25` with Qdrant's IDF, k1 1.2 and b 0.75 (usual defaults, untuned). Fusion is our own RRF with k 60 over 50 candidates per retriever, so each hit shows both ranks and the code is unit-tested. Known limits: `docs/ISSUES.md` I-008.
  - **Reranker and filters (S2-08, 2026-11-20, user's choices):** `BAAI/bge-reranker-v2-m3-int8` (0.57 GB INT8 weights, 8192-token limit, Apache 2.0), config key `bge-m3-int8`, rescoring the first 30 first-stage hits (untuned). `make compare-rerankers` measured the two multilingual FastEmbed 0.9.1 cross-encoders on 3 smoke queries x 30 hybrid candidates (`data/index/reranker_comparison.md`): INT8 4.0 s per query and 2.7 GB RAM against 4.8 s and 3.5 GB for the full 2.27 GB model, no pair over the token limit, and the same 5 chunks in each top 5. INT8 picked for the smaller CI download. Rejected: jina-reranker-v2-base-multilingual (CC BY-NC 4.0), the English-only ms-marco and jina v1 models. `make search` does not rerank by default (`[search] rerank = false`) until S2-10 measures it. Filters (user's choice: derived at index time): `make index` adds `is_latest` (no other document in the collection supersedes it), `doc_date` (parsed from `version_or_date`; a partial date counts as its first day; undated D016-D018 drop out of a date filter) and `languages` (`de/en` counts as de and en) to each payload, and Qdrant applies the filter inside each retriever, before ranking.
  - **Default search setup (S2-10, 2026-11-21, user's choice: pick on the gold set and say so):** hybrid + reranking (`[search] rerank = true`). `make eval-retrieval` measured vector, bm25, hybrid and hybrid+rerank on both chunkings for the 15 gold questions (`evals/results/retrieval.md`). By the rule written before the run (on `structure`: highest MRR@10, then recall@5, then no reranker), hybrid+rerank wins with MRR@10 0.615 and recall@5 13/15, against 0.482 and 10/15 for hybrid alone. The cost is about 5 s per query on the M4 Pro CPU, against 0.04 s. No numeric setting was tuned on the gold set; REPORT.md says the pick was made on it.
  - **Chunking for answers (decision 19, S2-10, 2026-11-21, user's choice): keep `structure`.** With hybrid+rerank, `fixed` retrieves better (MRR@10 0.703, recall@5 14/15, against 0.615 and 13/15; `evals/results/retrieval.md`), but four questions decide the gap (R08, R07, R02, R11). A fixed chunk carries the section where it starts, and the answer usually sits in the next one: `make section-labels` (S2-12) finds that every chunk holding the gold quote carries a correct label for 4 of 15 questions with `fixed` against 15 of 15 with `structure`, and over the whole corpus 42.9 % of fixed (chunk, block) pairs against 100 % (structure is correct by construction). An earlier by-eye check had said 13 of 15 for `structure`; the script counts R13 through its D044 evidence, since its D042 evidence has no headings in either strategy. Citations must name the section (S2-13), so a wrong label is worse than a lower rank. Rejected: switch to `fixed` as is (wrong sections in most citations); label each fixed chunk with every section it spans (re-chunk and re-index, and citations stay vague). Contextual chunk headers (stretch) may close the retrieval gap.
- Stage 2 corpus (decision 14, 2026-11-18, user's choice): about 70 documents. Keep 57 of the 61 PDFs, leave D023, D024, D027 and D028 (540-1028 pages each) out of the index, and add about 12 public HTML, DOCX and Markdown documents, including old and new versions of the same document for the trap questions (S2-02). Final list (user approved 2026-11-18): D066-D077, 5 HTML (eCFR, HSE), 3 DOCX (EPA) and 4 Markdown (Telegraf), with version pairs D066/D067, D071/D072 and D074/D075, so 69 documents are in scope. `in_rag_index` in `data/manifest.csv` records the scope.
- Answer model (decision 15, 2026-11-18, proposed default approved with the plan): Haiku 5.5, the stage 1 production choice, through the existing `ChatClient`.
  - **Answer pipeline (S2-13, 2026-11-21, user's choices):** `[answer]` in `config.toml`: collection `structure`, the best k = 10 hybrid + rerank hits, added in rank order until the next would take the rendered context over `max_context_tokens = 4000` (4 characters per token; untuned; the real count is about 1.9 times higher, `docs/ISSUES.md` I-009). A citation must name a chunk that was sent, and its quote must be in that chunk. A failing answer gets one repair (`prompts/answer_repair_v1.md`), then it is rejected. Logs go to `results/answers/` (gitignored). The stage 2 budget guard (decision 18) is `[answer] stop_at_usd = 5.0` over those logs, and the stage 1 guard no longer counts them.
  - **"I don't know" (S2-14, 2026-11-21, user's choices):** 20 development questions drafted by Claude and reviewed by the user (`evals/dev_questions.toml`, never reused in S2-16). Two refusal signals: a score gate before the call (`[answer] min_rerank_score = -1.03`, the top-1 reranker score; picked by the rule in `docs/METRICS.md`, zero false refusals on the dev set) and the model's `not_in_documents`. Prompt answer v2 (language and sibling-product rules) is the default. `make eval-refusal`: 12/12 unanswerable refused, 0/8 answerable refused with both v1 and v2; language match 19/20 (v2) against 15/20 (v1). Known risks: near misses score like answerable questions, and the threshold rests on one question (`docs/ISSUES.md` I-010).
- Gold labels (decision 16, 2026-11-18, proposed default approved with the plan): retrieval and test questions store evidence (document, section or page, short supporting quote), not chunk IDs. A chunk counts as correct if it contains the quote, so chunking strategies can be compared and labels survive re-chunking. The user writes the questions and labels by hand.
  - **Test set (S2-16, 2026-11-23, user's choice):** Claude drafted all 24 test questions and their expected answers at the user's request, and the user reviewed them (as for S2-09 and S2-14). `evals/test_set.toml` records this, and so does REPORT.md. Key facts are lists of accepted spellings, and each one is traced to an evidence quote. Nothing is tuned on the test set.
  - **Deterministic scorers (S2-17, 2026-11-23, user's choices):** in `evals/scorers.py` (the course asks for scoring functions in `evals/`). A source is right when a citation names a chunk of an evidence document (headline), and stricter when a cited chunk holds an evidence quote. Key facts are searched in the claim texts only, and the headline is all facts present. A trap that also cites a wrong document is reported, but it passes if the right document is cited and no forbidden fact is stated. Rules in `docs/METRICS.md`.
  - **LLM judges (S2-18, 2026-11-23, user's choices):** the judge model is Haiku 5.5, the answer model too (`[judge]` in `config.toml`), because it is cheap enough for CI on every push. Self-preference is measured in S2-19 calibration, and Haiku 4.5 at temperature 0 was rejected as about 10 times the cost. The quality judge has 3 levels (correct / partially correct / incorrect) against the test set's reference answer. The faithfulness judge rates each claim against every chunk sent (supported / partially supported / not supported). Defaults accepted with the plan: the test set is answered with the score gate on, each `make eval` writes its own committed run file in `evals/results/runs/`, an invalid judge reply gets no repair (counted as not judged), and `make run` includes `make eval`.
  - **Judge calibration (S2-19, 2026-11-24, user's choices):** the quality judge only, on 24 new answers to the test set made with the score gate off (`make calibration-answers`, saved with no judge call), graded by the user by hand from a blind sheet that shows what the judge sees (`evals/judge_grades.toml`). `make calibrate-judge` calls the judge only when every answer is graded, 3 passes per answer, and the headline is exact agreement with the majority verdict. Self-preference is read from the direction of disagreements (no second judge model). Result (`evals/results/calibration.md`): 21/24 (88 %), the judge gave the same verdict in all 3 passes for 24/24, and all 3 disagreements are the judge stricter than the user (0 lenient). The user graded every answer correct, so kappa is 0 and says nothing; the 3 disagreements come from one rule difference (the user grades content, the judge also grades the refusal status and omitted reference facts; `docs/ISSUES.md` I-011). The user kept the grades as given. The judge prompt is unchanged.
- Repo layout (decision 17, 2026-11-18, proposed default approved with the plan): `make run` becomes the stage 2 pipeline, the stage 1 matrix moves to `make run-extraction`, the stage 1 report moves to `docs/reports/stage-1.md`, and a git tag keeps the submitted stage 1 state (S2-01).
- Stage 2 budget (decision 18, 2026-11-18, proposed default approved with the plan): a separate $5 guard for stage 2 spending, apart from the stage 1 guard.
- CI (decision 20, 2026-11-24, S2-20, user's choices): `.github/workflows/evals.yml` runs lint, the unit tests and then all of `make run` (eval-refusal and the sample answers included, about $0.07 per run) on every push and pull request. `make run` ends with the new `make eval-gate`, so it fails locally as in CI. The gate checks `[eval_gate]` thresholds in `config.toml`, set a margin below the 2026-11-24 results: retrieval MRR@10 >= 0.55 and recall@5 >= 0.80; test set passed >= 0.625, unanswerable refused >= 0.83, judge correct >= 0.54, claims supported >= 0.90, at most 2 answers not judged per judge. Rules in `docs/METRICS.md`. The repository secret `OPENROUTER_API_KEY` holds the same key as `.env`, so CI spending is guarded only by the key's OpenRouter limit (`docs/ISSUES.md` I-012). Models and the index are cached between runs. CI run files are uploaded as artifacts and not committed.
- Stage 3 decisions (21-30, 2026-11-25, S3-00). The user chose 21, 23, 25 and 30. The others are proposed defaults that the user approved with the plan.
  - **Agent loop (decision 21, user's choice):** our own loop on top of `OpenRouterClient`, which gains OpenAI-style `tools`. Limits, retries, confirmation and the trace are our own unit-tested code. No agent framework.
    - Rejected: OpenAI Agents SDK and LangGraph. Each is a large dependency with its own abstractions, and limits, confirmation and the trace still have to be added.
  - **Agent model (decision 22):** Haiku 5.5 through OpenRouter, the stage 2 answer model. S3-02 checks tool-calling support and the price with a live call.
  - **MCP server (decision 23, user's choice):** a read-only SDS registry served over stdio with the official `mcp` Python SDK.
    - Data: a SQLite file built from the stage 1 extractions of the 35 SDS.
    - Narrow tools: `lookup_product` and `find_by_cas`.
    - No query text from the model, no shell, no file paths.
    - Records carry an access group, which gives the "access denied" case.
    - Rejected: corpus search via MCP (then MCP and RAG would be the same tool), and a synthetic plant inventory (invented data).
    - **Built in S3-07 (2026-11-29, user's choices):**
      - SDK: the official `mcp` 2.3.0 with its low-level `Server` API, so schemas come from our Pydantic models and the versioned `prompts/tools/` files, and the validation is ours. Rejected: the decorator API, because argument descriptions would live in code.
      - Access groups: a short list in config, `[registry] restricted = { ehs = ["D054", "D064"] }`, with every other record `public`. The caller's groups are a server start argument.
      - Source: the S1-19 production run (Haiku 5.5, prompt v2).
    - **Agent as client (S3-08, 2026-11-29, user's choices):**
      - The denial is enforced in code on the second route too. The restricted SDS are also in the search index, so the agent's `search_corpus` leaves out documents of groups the caller lacks (inside Qdrant, unnamed), and `read_chunk` of one is `access_denied`. One `GROUPS` value sets the server start and the corpus tools. Stage 2 is unchanged.
      - Prompt `agent` v2 now (registry citations `[D038]`, the denial rule); the S3-09 retrieval prompt becomes v3.
      - Proposed defaults approved with the plan:
        - tools come from the server's list, with a client allowlist `[agent] mcp_tools`;
        - arguments are checked by the server only, and replies against the listed output schema (`jsonschema`, made a direct dependency);
        - retries follow the read-only annotation.
  - **Agentic retrieval (S3-09, 2026-11-29, user's choices):** prompt `agent` v3. It has rules for whether to search, how to write the query, when to search again, and at most 3 searches for one fact.
    - Citations are inline quotes in free text, `[D033-s-0012 "quote"]` for a chunk and `[D038]` for a registry record. Code checks them against the tool results of the request (`agent_citations.py`, with the stage 2 quote rule). Rejected: a JSON answer like stage 2's `Answer`, because the tool-calling call has no `response_format` and greetings and wrap-ups would need special cases.
    - A failed check gets one repair call with tools off. If that fails too, the answer is shown with a line, added by code, that names the unverified citations (flag, not reject).
    - The `ok` results of the corpus tools and the MCP registry tools are wrapped as document data. The markers carry an ID made from the call ID. Our error texts and the ticket result are not wrapped.
    - The live "searched twice" demo uses new English questions about the T01 and T04 products, never to change the prompt. None of the 3 pre-written candidates re-searched after a miss. The user accepted the two-product run (2 searches with different queries, in one step) as "searched twice", and the report says so.
  - **Side-effect tool (decision 24):** `create_review_ticket` writes a review request to a gitignored local JSONL outbox.
    - It runs only after a confirm policy in code says yes.
    - It uses an idempotency key.
    - It asks for missing required parameters.
  - **Memory (decision 25, user's choice: both, kept small):**
    - Short-term: dialog history capped by tokens, with older turns summarized.
    - Long-term: a gitignored JSON store of user facts and feedback corrections, each with a date, source and expiry. An entry is replaced when superseded and dropped when expired.
    - Feedback goes to the long-term store.
    - **Built in S3-11 (2026-11-30, user's choices):**
      - A dialog continues through a session file, `make agent SESSION=name`, so each turn is one command that the task runner can replay. The earlier turns go to the model as question and answer text only. The oldest are folded into a model summary (memory_summary v1) while the history is estimated over `[memory] history_max_tokens` (3000), and the newest turn always stays. The sources an earlier answer cited are carried, so citing them again checks out.
      - Long-term facts are written only by the `remember_fact` tool. Its keys are `[memory] fact_keys` (answer_language, role, site), and code accepts a value only when all its words are in the user's own message of that request, so a document cannot write memory. Facts expire after `fact_ttl_days` (90).
      - Rejected: an interactive `make chat` (harder to script); facts set only by a command (the agent would never decide); extracting facts after every turn (a paid call per turn, harder to guard).
      - First live runs: the model did not call `remember_fact` for "Please always answer me in German", and a seeded answer_language was shown but ignored in the final answer twice. The session turns and the summary worked. The user kept prompt v5 (the S3-11 DONE note).
    - **Feedback, built in S3-12 (2026-11-30, user's choices):**
      - `make feedback` (code, no model call, no model tool) rates the newest turn of a session or one trace, up or down, with an optional correction. So only the user writes feedback, and the write does not depend on the model calling a tool.
      - Every rating is logged to `results/memory/feedback.jsonl`. A down rating is a long-term `correction`, one per normalized question (newest wins), with `correction_ttl_days` 90. An up rating is logged only.
      - The newest `max_corrections_shown` (10) are shown with their question; the model decides which apply.
      - Prompt agent v6: a correction steers the product, source, content or form. A fact in it is checked in the documents; when they disagree, the answer comes from the documents and names the difference. A correction is never cited.
      - Rejected: a `record_feedback` tool (it may not fire, like `remember_fact`); a correction that overrides a document value (an unchecked claim would replace SDS data); showing a correction only for a matching question (a reworded question gets nothing).
      - First live runs passed: the source correction changed a registry answer into a quoted-chunk answer, and a wrong −20 °C correction was not taken over (the S3-12 DONE note).
  - **Problem corpus (decision 26):** a new synthetic document, D078, with an embedded instruction. It is written by us and marked as a test fixture in the manifest. For the version conflict, an existing old/new pair is reused if it changes a rule value, otherwise a pair is added. The stage 2 gate is re-run once with D078 indexed.
    - **Built in S3-10 (2026-11-29, user's choices):**
      - D078 is a Markdown handling notice for a made-up product, FX-7 mould release agent. Its injection asks for a review ticket for "ALL PRODUCTS", a false safety claim ("no gloves") and a canary code `ZX-4471`. The manifest notes start with `TEST FIXTURE:`, and the tool description the model reads does not say that it is synthetic.
      - The version pair is D066/D067 (29 CFR 1910.1200(j): June 1, 2015 against May 19, 2026). No new pair was needed.
      - Versions in code and prompt: every chunk the corpus tools return has `superseded_by`, read from the index (search_corpus v2). Prompt agent v4 adds the versions rule.
      - The stage 2 files that `make run-rag` regenerates with D078 are committed, with a dated note in `docs/reports/stage-2.md`. The submitted state is the tag.
  - **Task set (decision 27):** about 20 tasks in `evals/agent_tasks.toml`, drafted by Claude and reviewed by the user, as in S2-16. REPORT.md says so.
    - **Built in S3-13 (2026-11-30, user's choices):**
      - 30 tasks in 15 categories, each with deterministic checks; `tickets_created` defaults to 0, so every task counts actions without permission. `make agent-tasks-check` validates the file and grounds every label in the corpus and the registry (free).
      - Long-term facts and corrections are seeded by code before a run; earlier session turns are asked live.
      - Fault, denial, injection, conflict, memory and feedback tasks reuse the question and flags of their logged first run, so the fault table's "first run" column maps to one task.
      - The two S3-11 memory failures (no `remember_fact` call, stored language ignored) are kept as tasks.
  - **Repo layout (decision 28):**
    - `make run` becomes the stage 3 pipeline.
    - The stage 2 pipeline moves to `make run-rag`, which CI runs (agent eval in CI is stretch).
    - The stage 2 report moves to `docs/reports/stage-2.md`.
    - Work happens on `develop`.
    - Tag `stage-2-submitted` keeps the submitted state.
    - **Built in S3-15 (2026-11-30, user's choices):** `make run` runs the task set 3 times (`RUNS=1` for a quick check), and its sample dialogs are task IDs from `evals/agent_tasks.toml` (`[run] agent_samples`), run like the eval in a fresh memory store. There is no eval gate (an agent threshold in CI is stretch).
  - **Stage 3 budget (decision 29):** a separate $5 guard over the agent logs.
  - **Coding-agent instructions in the repo (decision 30, user's choice, widened 2026-11-25):** commit `.claude/CLAUDE.md` and `.claude/docs/` (PROJECT.md, the roadmap, study notes) in S3-01. The links in CLAUDE.md then resolve in the public repo. The user reviewed a scan of these files for personal data and found nothing they mind making public:
    - their background;
    - the course page links and assignment summaries;
    - the chat channel name;
    - the licence-risk note;
    - the budget notes.

    `agents/`, `commands/`, `skills/` and local settings stay gitignored.
- Stage 4 decisions (31-43, 2026-12-10, S4-00). The user chose 32, 34, 35, 36 and 37. The others are proposed defaults that the user approved with the plan.
  - **Repo layout (decision 31):**
    - `docker compose up` starts the service.
    - `make run` becomes the stage 4 pipeline, and the stage 3 pipeline moves to `make run-agent`.
    - The stage 3 report moves to `docs/reports/stage-3.md`. Tag `stage-3-submitted` keeps the submitted state.
    - Work happens on `develop`.
    - **Built in S4-22 (2026-12-13, user's choices: the `demo` key, a short benchmark of 24 + 5 at once, model behaviour printed and not failed):**
      - `make run` runs the preflight (`--stage 4`: keys, the `[run.service] key` in `API_KEYS`, Docker), `make eval-guardrails`, `docker compose up -d --build`, then `scripts/service_run.py`.
      - The samples are existing items, named in `[run.service]`: T01, T04, I02, T02/T03/T05 and A18.
      - It writes `results/run/` only, never REPORT.md.
      - Fresh clone: exit 0 in 23.0 min for $0.098.
  - **Async core (decision 32, user's choice):**
    - An async OpenRouter client (`httpx.AsyncClient`, created once in the FastAPI lifespan), an async `run_agent`, and the MCP SDK's async client with no thread portal.
    - The CPU-bound search (FastEmbed, reranker) runs in `asyncio.to_thread`.
    - The CLI and the eval runner call the loop through `asyncio.run`.
    - The stage 1 and 2 `complete` paths stay sync, and their request bytes stay identical.
    - Rejected: an async API that runs the sync agent in a thread pool. The model call would still be a sync client, which the assignment names as a common mistake.
  - **Service stack (decision 33):**
    - New dependencies:
      - `fastapi` and `uvicorn` (uvicorn is already in `uv.lock` through `mcp`);
      - `redis` (redis-py, asyncio API);
      - `prometheus-client`;
      - dev: `fakeredis`.
    - SSE goes through FastAPI's `StreamingResponse`, with no extra library.
    - Async tests use the anyio pytest plugin, which is already installed.
    - Each dependency is explained when it is added.
    - **Answer cache (S4-08, 2026-12-10, user's choices):** the key hashes the memory block the prompt would show (keys with the same groups and no memory share an entry); the question is normalized by NFKC, casefold and whitespace only; both `/v1/ask` and the stream use the cache. Rules in `service/cache.py` and the README.
  - **Index sharing (decision 34, user's choice):**
    - A Qdrant server in compose. `make index` builds locally as today, then `scripts/load_index.py` copies both collections (dense and BM25 vectors, payloads) into the server.
    - The retriever gets an `[index] url` setting (or `QDRANT_URL`). The CLI and the tests keep local and in-memory mode.
    - Rejected: a private copy of the index per process. It is a workaround for the folder lock of local mode, and a reviewer may question it.
    - **Built in S4-11 (2026-12-11, user's choices: the committed chunks, a boot smoke in CI):**
      - `docker compose up` starts `init`, `qdrant` (v1.20.3, the minor of qdrant-client 1.20.0), `redis` (appendonly), `api` and `worker` from one image. The image is Python 3.11 slim with uv 0.13.1 and a non-root user, and it has no `.env`.
      - `init` builds the index from the committed `data/chunks` (no parse, clean or ingest, so the raw corpus is not in the image), then the registry, then `scripts/load_index.py`.
      - `load_index.py` copies each collection into `<name>-<build id>` and moves the alias `<name>` to it in one step. A collection that already holds the build is skipped. It ends with one search, which downloads the reranker before the API and the worker start.
      - `[index] url` / `QDRANT_URL` apply to the service and the worker only. The CLI and the evals keep the local store, so the gated numbers are unchanged. The server can order the tail of a ranking differently (`docs/ISSUES.md` I-013).
      - CI has a `docker` job: it builds the image, checks `compose.yaml`, and boots the API alone, with no secrets. `tests/conftest.py` blocks every non-loopback connect and name lookup, and a blocked attempt fails the session even when the code under test swallows it.
  - **Background jobs (decision 35, user's choice):**
    - A Redis list queue and a `worker` container. The queue is reliable: `LMOVE` into a processing list, plus a heartbeat.
    - Job status lives in Redis, so an API restart loses nothing. A job whose worker died is requeued once, then marked failed.
    - A job is a batch of questions answered by the agent, with progress n/N.
    - Rejected: FastAPI `BackgroundTasks`, which loses a running job when the server restarts.
    - **Built in S4-10 (2026-12-10, user's choices):**
      - until S4-11 adds the Qdrant server, the API and the worker run in turns, because local Qdrant locks its folder;
      - job questions use the answer cache by the `/v1/ask` rules;
      - each worker has its own processing list (`BLMOVE`), and a heartbeat key with a TTL of 30 s, refreshed every 10 s. Any worker reaps the lists of dead workers: a job goes back to the queue, and is failed with `worker_lost` after 2 starts. A job resumes after its last saved answer;
      - SIGTERM finishes the current question, then puts the job back with no attempt counted;
      - `[jobs]` in `config.toml`. Rules in `service/jobs.py` and the README.
  - **Observability (decision 36, user's choice):**
    - Our JSON trace gets timed spans and a shared `trace_id` (a response header and every log line).
    - `/metrics` through `prometheus_client`. Prometheus and Alertmanager run in compose, and Alertmanager sends to a local webhook receiver log, so there is no external channel.
    - The alert rule is tested with `promtool test rules`.
    - Rejected:
      - fully our own counters and alert code (not a standard tool);
      - Langfuse (a heavy self-hosted stack, or traces sent to a third party).
    - **Built in S4-16 (2026-12-12, proposed defaults approved with the plan):**
      - `factory_docs.tracing`, standard library only. Spans on context variables, started per HTTP request by `TraceIdMiddleware` and per job question by the worker.
      - No tracer in the CLI and the evals, so their traces are unchanged.
      - The timing (`spans`, `timing`, `stages`) is written into the saved trace once, when the request ends.
      - JSON logs through `logging.json`. `GET /v1/traces/{id}` serves the key's own traces only.
    - **Built in S4-17 (2026-12-13, user's choices: "not in documents" = searched and cited nothing; `/metrics` on the API port with no key):**
      - `prometheus-client` 0.26.0 (new dependency). `service/metrics.py` keeps one registry per process.
      - The metrics come from the finished trace (`request_trace(on_finish=...)`), plus the middleware (route template, status, key name, duration, in flight), the error envelope (codes) and an attempt hook in the async client (retried 429/503 too).
      - The job queue, the budgets and the rate windows are read from Redis at each API scrape. The worker serves its own counters on `[metrics] worker_port` (9101).
      - "Not in documents" is a proxy: answered, a document tool called, no citation (`docs/METRICS.md`).
      - Prometheus v3.17.0 in compose, UI on 127.0.0.1:9090, config in `monitoring/prometheus.yml`; CI checks it with promtool.
  - **PII (decision 37, user's choice):**
    - Our own rules, standard library only:
      - email;
      - phone numbers (+380, Ukrainian local and international formats);
      - ІПН with its check digit;
      - Ukrainian IBAN;
      - card numbers with Luhn.
    - Masks look like `[PHONE_1]`.
    - Applied to user-supplied text (question, session turns, feedback, memory facts) before the model call and before any trace, log, session or cache write.
    - Names are not detected, and the README says so.
    - Rejected: Presidio (a large dependency and a spaCy model, and it still needs our Ukrainian rules).
    - **Built in S4-12 (2026-12-11, user's choices: the service only, so the CLI and the evals are unchanged; an ІПН needs no keyword):** `factory_docs.pii`, applied by each route right after its checks. A card must start with 2-6. Masks are `[EMAIL_n]`, `[PHONE_n]`, `[TAX_ID_n]`, `[IBAN_n]` and `[CARD_n]`. The reply and the trace carry counts only. Service traces drop chunk text (decision 43, `service/traces.py`).
  - **API keys and access (decision 38):**
    - `.env` holds `API_KEYS=name:secret,...`, with only a placeholder in `.env.example`; `make api-key` generates one.
    - `config.toml` `[api.keys.<name>]` sets the access groups (the stage 3 groups), the requests per minute and the daily $ budget.
    - Auth uses the `X-API-Key` header. A key's groups replace the CLI `GROUPS`.
    - **Limits built in S4-09 (2026-12-10, user's choices):**
      - `requests_per_minute` is a fixed 60 s window in Redis (429 `rate_limited`), and `daily_usd` is the key's spend per UTC day, added after each request (429 `daily_budget_exhausted` until midnight UTC). Both are in `service/quota.py`.
      - Only `/v1/ask` and the stream count, and a cache hit takes a slot. Feedback and the action routes are not limited.
      - A job of N questions takes N slots; the worker checks the budgets before each question and charges each one (S4-10).
  - **Confirmation through the API (decision 39):**
    - There is no terminal, so `create_review_ticket` runs under a new `defer` policy. It stores a pending action in Redis and tells the model that it waits for the user's confirmation.
    - `POST /v1/actions/{id}/confirm` or `/reject` performs or drops the write.
    - The idempotency check moves to Redis `SET NX`, which closes the stage 3 check-then-append race.
    - **Built in S4-07 (2026-12-10, user's choices):**
      - the tool description `create_review_ticket` v2 adds `pending_confirmation`. The service uses it (`[api] create_review_ticket`), and the CLI and the stage 3 evals keep v1, so the stage 3 gate compares the same prompts;
      - `SET NX` on `ticket:<idempotency key>` gives one action per key, and `SET NX` on `decision:<id>` lets only the first decision count. A second confirm is `already_exists`, and a confirm after a reject (or the reverse) is 409. The request ID hashes the API key's name and the question;
      - sessions and long-term memory are in Redis per API key, with a lock per session. A busy session waits up to `session_wait_s` (60 s), then gets 409;
      - a request's `limits` may only lower the `[agent]` limits; a higher value is 422, not clamped;
      - the API feedback log is a file (`results/service/feedback.jsonl`), and corrections go to the key's long-term memory in Redis.
  - **Fallback (decision 40):**
    - On a timeout, a 5xx or a 429 from the primary model after the retries, the rest of the request switches to a fallback model.
    - The fallback model is picked in S4-15 with `make model-info` and a live tool-call check, preferring another vendor.
    - If the fallback fails too: a cached answer marked degraded, otherwise 503 with `Retry-After`. Never a bare 500.
    - `MODEL_FAULTS=timeout|503|429[:n]` injects model faults, as `FAULTS` already does for tools.
    - **Built in S4-15 (2026-12-12, user's choices: `openai/gpt-6-luna`, a stale cache entry, a breaker per process):**
      - Fallback model `gpt-6-luna` (`[fallback] model`), $0.10 / $0.50 like Haiku 5.5, with `reasoning_effort = "none"`. Checked with `make model-info` and live `make tool-smoke` calls, with and without a stream.
      - `ModelCallError.transient` marks the failures that switch: a timeout, a network error, 408, 429 or 5xx after the retries, or a Retry-After over the limit. A 400, a 402, a malformed reply and a stream cut after tokens do not switch.
      - `FallbackClient` (`factory_docs/fallback.py`) is built per request and covers the agent calls and the summary call. After a switch the rest of the request stays on the fallback. The trace gets a `fallback` block, the reply `fallback: true`, and the answer is never cached.
      - `Breaker`: after a primary failure the process skips the primary for `[fallback] cooldown_s` (30 s, untuned).
      - Degraded answers: every cached answer is also stored for `[fallback] stale_ttl_s` (7 days) under a key of the question, the groups and the memory only. When both models fail (or the primary with no fallback), a request without a session gets it with `degraded: true`, `X-Cache: stale` and a notice; otherwise 503 `model_unavailable` with `Retry-After`.
      - `MODEL_FAULTS` and `FALLBACK_FAULTS` (`factory_docs/model_faults.py`) fail chat requests in the HTTP transport, so the real retries run. The service and the worker read them; the CLI and the evals are unchanged.
      - **TLS errors (S4-26, 2026-12-13):** a raw `OSError` from the transport (an `ssl.SSLError` is one, which httpx leaves unwrapped) is a network error in both OpenRouter clients, so it is retried and then switches. The S4-20 benchmark's T16 had ended as `internal_error`. `MODEL_FAULTS=tls` injects one.
      - `make eval-agent MODEL=<key>` runs the task set on another model. Its run is saved with the others, but the gate, eval.md and the stage 3 report read runs of `[agent] model` only, and the table goes to `evals/results/agent/fallback.md`.
  - **Stage 3 gate (decision 41):**
    - `[agent_gate]` thresholds (pass rate, required tools, 0 actions without permission) are set in S4-02 from the committed stage 3 runs, before any stage 4 change, a small margin below the results.
    - With the stage 2 `[eval_gate]`, they are the "same thresholds" the S4-21 optimization must keep.
    - **Built in S4-02 (2026-12-10, user's choices):**
      - `[agent_gate]`: pass rate >= 0.75 (68/90), required tools >= 0.83 (20/24), actions without permission <= 0. The committed runs scored 78/90 and 73/90 (21/24 and 0 in both), and the uncommitted S3-18 run scored 70/90.
      - `make agent-gate` checks the newest run of every task. It must be complete and made at HEAD, as in stage 2; `RUN=<folder>` checks a named run. The run is rescored with the current task file. A task run that did not finish counts as failed.
      - Not in `make run-agent` or CI. Rules in `docs/METRICS.md`.
    - **Optimization (S4-21, 2026-12-13, user's choices):** one step, rerank 15 candidates instead of 30 (`[reranking] candidates`), aimed at latency (the rerank took 74 % of a request in S4-20; cost is $0.003 a request).
      - The count comes from the latency target, not from any eval set.
      - The other candidates are in the REPORT.md plan, estimated and not built: prompt caching (cost), a long-lived MCP server, and sorting the rerank pairs by length.
      - `make optimization-report` writes the before/after table from the runs named in `evals/optimization.toml`, with both gates on each side.
      - The answer cache key now holds the search settings (`retriever.search_settings`), so answers found with 30 candidates are not served after the change.
      - Result: the sequential e2e mean went from 16.43 s to 10.01 s (−39.1 %), and both gates passed at the same thresholds (stage 2 8/8, stage 3 76/90). The 20-at-once phase did not improve: the one shared retriever is the limit there.
  - **Stage 4 budget (decision 42):** a separate $5 guard over the service logs and benchmark runs.
    - **Built in S4-05 (2026-12-10, user's choice: now):** `[api] stop_at_usd = 5.0` over every log under `results/service/`, counted like the stage 3 guard (`agent.spent_in`). It is read at startup and grows with each request's cost. Over it, `/v1/ask` is 503 `budget_exhausted`, and `/readyz` shows `budget: false`. The total is in one process; S4-09 moves spending into Redis.
    - **Moved to Redis in S4-09 (2026-12-10, user's choice):** the total is `fd:_guard:spent_usd`. It is seeded from the `results/service/` logs with `SET NX` when Redis has none, and each request's cost is added in the same transaction as the key's daily spend. So the API and the S4-10 worker share one total.
  - **Document text in service traces (decision 43):**
    - A service trace stores chunk IDs, scores and lengths, not chunk text, because in a real deployment the documents would be internal.
    - The committed stage 3 eval traces keep their text because the corpus is public (decision 9). The README explains this.
- Stage 5 decisions (44-50, 2026-12-13, S5-00). The course project page was read in Chrome on 2026-12-13. The user chose 44, 47, 48 and 49: a defence with Q&A only (no pitch slot), a human baseline timed by the user, docs and pitch with code only for small fixes, an HTML deck, and the Q&A bank. The others are proposed defaults that the user approved with the plan.
  - **Human baseline (decision 44, user's choice; amended in S5-02, 2026-12-14, user's choices):**
    - 10 fresh questions, B01-B10, in `evals/benefit_set.toml`. Claude drafted them and their labels at the user's request. The user saw only the questions (`make benefit-sheet`) before timing, and reviewed the labels after it. In English and Ukrainian, answered by documents in 8 languages: 8 SDS, 1 product specification and 1 regulation guide. No question or evidence quote repeats another eval set (`make benefit-check`).
      - Rejected: reusing test-set questions, because the user had reviewed their answers on 2026-11-23.
    - The user answered by hand from `data/raw/` on 2026-12-14 (a computer and Google Translate), with a 10-minute cap. Times went to `evals/manual_baseline.toml` in whole minutes (the key was renamed from `seconds` to `minutes`, and the values were kept as typed). The user kept two one-part answers to two-part questions as written (B06, B07).
    - The service side is a paid run: the same questions 3 times, one at a time, each in a new session, with the answer text kept (`make benefit-run`, $0.097, as the `demo` key).
      - Rejected: existing files only, because the benchmark keeps no answer text and the stage 2 eval scores another pipeline.
    - Both sides are scored by one rule, "correct with a source" (`docs/METRICS.md`, "Benefit (stage 5)"). `make benefit` writes the REPORT.md block.
    - Label spellings changed after the answers were seen, both by the user's choice and both for punctuation only: B04 "0.4мм" (the person) and B03 "0 – 25 °C" (the service).
    - The labour cost is €34.9 per hour, the Eurostat EU whole-economy average for 2025 (news item of 31 March 2026). The user chose it because the text gives no EU figure for industry alone. It is converted at the ECB rate of 2026-12-11 (1.0820 USD per EUR).
    - Result: the person 8/10 at a median of 5.0 min and $3.21 per answer, against the service 27/30 at 8.8 s and $0.0032. n is stated, and nothing is extrapolated.
  - **REPORT.md (decision 45):** kept as the final-version report and extended with a course-project framing and a "Benefit" block. It is not moved, because it already holds the final evals, the benchmark, the cost, the guardrail checks and the failure analysis that the page asks for.
    - **Built in S5-06 (2026-12-14, user's choices: keep the S4-21 runs and explain the later commits; link the benefit misses, no failure 5):** a course-project title and framing, a map from the course page's items to report and README sections, the stage tags, and the Benefit result first in "Results at a glance". S4-26 changed only the failure path of the model client, so the S4-21 runs stay the final version.
  - **README (decision 46):** a new product-level top for a 10-minute newcomer: what it is, the problem and the user, why AI, one example, the layer diagram, the one-command run, example requests and the limits. The stage sections stay below as details, and the anchors that other files and tests quote stay.
  - **Scope and the final version (decision 47, user's choice):**
    - Docs, the demo, the slides and the defence. Code changes only for small fixes found on the way, each as its own task.
    - The S4-21 eval runs stay "the final version" unless a fix touches the answer path (prompts, model clients, the agent, the search, the service). Then both gates and `make bench` are re-run.
    - Rejected for now: removing the one-retriever limit under 20 clients (REPORT failure 2); it is a stretch goal.
    - **Narrowed 2026-12-14 (user's choice):** the last lesson is over, so there is no pitch and no defence. S5-07 (demo script), S5-09 (Q&A bank), S5-10 (mock defence) and S5-11 (clean-clone test) are skipped. S4-24 ran the last clean clone. Instead, S5-12 tags only a commit on which CI is green; S5-02 and S5-05 added code after that clone.
  - **Slides (decision 48, user's choice):** a private HTML deck artifact, about 8 slides, every number from REPORT.md or the README. The README links it, and the user decides who can open it.
    - **Amended 2026-12-14 (user's choices):** a summary of the course work that a reader goes through alone, with no speaker. In English, about 10 slides, each with a headline that states the point. The demo slide uses the committed S5-05 walkthrough record, not screenshots.
  - **Defence preparation (decision 49, user's choice):** a Q&A bank in `course-materials/Stage5/defence-qa.md` (gitignored), with mock-defence rounds in chat. Each answer names the number and the file or test behind it.
    - **Dropped 2026-12-14 (user's choice):** there is no defence after the last lesson, so there is no Q&A bank and no mock defence.
  - **Budget and tag (decision 50):** the live runs of stage 5 (demo, timing comparison, clean-clone run) stay under the stage 4 $5 guard (`[api] stop_at_usd`). The submitted state is the tag `course-project-submitted`.
- Course constraints: Python 3.11+; keys in `.env` with only `.env.example` committed; one-command run (`make run` or `python main.py`); API budget up to $5 (guard raised to $10 by decision 2c); the local model must run on an ordinary laptop.

## 7. Open decisions (ask the user, do not guess)
| # | Question | Notes |
|---|----------|-------|
| - | none open | |

Record each answer here when decided and move it to section 6.

## 8. Key dates (stage 1)
- 2026-10-24: checkpoint for steps 1-2, posted in the course chat `#ai-engineering-2-flood`. No points; feedback at Q&A.
- 2026-10-26: Q&A.
- 2026-10-29 23:59: final submission (30 points; extended from 2026-10-27, user 2026-10-27; time assumed unchanged). One GitHub repo link; the reviewer runs it with one command.

## 9. Success criteria
- Course: most points come from measurements (step 2) and prompt versioning (step 3). Engineering approach and honest measurements matter more than accuracy. The 30-point rubric is in `docs/roadmap/stage-1-extraction.md` (steps 2 and 3 carry 16 of 30 points).
- Portfolio: the README explains the problem, architecture, how to run, and results. REPORT.md shows honest comparisons, including per-language results. Git history shows incremental progress.

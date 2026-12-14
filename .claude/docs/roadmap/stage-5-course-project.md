# Stage 5: Course project (the whole system as a product)

Status: SUBMITTED 2026-12-14. Last updated: 2026-12-14.

Assignment: https://docs.superhuman.com/d/2-AI-Engineering_d0Z0RsMXXN6/_suqPVyGd#_luZqec36 ("Курсовий проєкт", 50 points + 1 bonus). The page needs JavaScript, so open it in a browser.

Course dates on the page:
- 10.12: the pitch (about 5 min).
- 7 days after the pitch: fix what it found.
- 17.12, 23:59: hand-in of one repository link.

The user has no separate pitch slot: the repo is handed in by 17.12 and defended in a technical Q&A (user, 2026-12-13). The slides are optional on the page; the user wants them as an HTML deck.

**Scope narrowed 2026-12-14 (user's choice):** the last lesson is over, so there is no pitch, no defence and no Q&A. The deck (S5-08) is a summary of the course work that the teacher reads alone, followed by the hand-in (S5-12). S5-07, S5-09, S5-10 and S5-11 are skipped (decisions 47, 48 and 49 amended).

A summary of the page is in `course-materials/Stage5/course-project-summary.md` (gitignored). It matches the course project part of `course-materials/Stage4/homework-4-summary.md`, read 2026-12-10.

## Goal
Present the system from stages 1-4 as one product that solves a real problem, that another person understands in 10 minutes, runs with one command and can trust. The cases checked techniques; the course project checks:
- the business case: who the user is, why AI and not a simpler tool, and a measured benefit;
- coherence: the production features work together, from request to answer;
- presentation: README, REPORT.md, slides, a live demo and answers to technical questions.

No new features. Code changes only for small fixes found on the way (decision 47).

## Course requirements (summary of the page)
- **Business problem.** Who the user is, what hurts, how they solve it now, one number if there is one. Why an LLM, RAG or agent and not site search, a FAQ or a rules table (if one is enough, say so and say what the model adds). How to measure the benefit: share of questions answered correctly with a source, answer time, cost of a request against an hour of a person's work.
- **Pitch (about 5 min):** problem about 1 min; demo 2-3 min, one or two real requests end to end, ideally with a production feature (stream, "I don't know", blocked attack, trace); architecture and result about 1 min (the layer diagram and one or two numbers). A backup recording or screenshots in case the internet or the provider fails.
- **Repo:**
  - the code of blocks 1-4, run with one command;
  - `README.md`: problem and user, architecture diagram, how to run, example requests, limits;
  - `REPORT.md`: evals on the final version, benchmark and cost, guardrail checks, failure analysis;
  - a link to slides or a pitch recording (optional).

## Grading rubric (50 points + 1, from the course)
| Item | What is checked | Pts | Our tasks |
|---|---|---|---|
| Business problem and justification | User and problem; why LLM/RAG/agent and not simpler; a usefulness metric | 12 | S5-01, S5-02, S5-03 |
| Presentation and README | Understood in 10 min, one-command run; architecture diagram; honest limits | 10 | S5-04, S5-05, S5-08 |
| Production features | API, cache, rate limit, stream, jobs, fallback, Docker and CI working together | 12 | S5-05, S5-12 (built in S4-05 to S4-15) |
| Observability, monitoring, security | Traces, metrics, actionable alert, guardrails, PII, agent action limits | 10 | built in S4-12 to S4-18; presented in S5-04, S5-05 |
| Quality and coherence | Evals on the final version, failure analysis, cost of 1000 requests; one piece | 6 | S5-02, S5-06 (built in S4-20, S4-21, S4-23) |
| Bonus: presentation | Pitch in 5 min, live demo, clear problem | 1 | S5-08 (no pitch slot, so no live demo) |

The business case (12) is the item with the most weight, and the one stages 1-4 cover least: the README has one generic paragraph about the problem.

## Decisions for this stage
Decisions 44-50 are in `docs/PROJECT.md`. The user chose 44, 47 (scope), 48 and 49 on 2026-12-13 (defence with Q&A only; HTML deck; the user times the baseline; docs, pitch and small fixes). The others are proposed defaults approved with the plan.
- 44 human baseline;
- 45 REPORT.md kept and extended;
- 46 README for a newcomer;
- 47 scope and the final version;
- 48 slides;
- 49 defence preparation;
- 50 budget and tag.

## Phase A: Setup
- [x] **S5-00 Roadmap and decisions** (Claude). DONE 2026-12-13, reviewed by the user.
  - This file, `00-overview.md`, decisions 44-50 in `PROJECT.md`, `.claude/CLAUDE.md` (active stage 5), and `course-materials/Stage5/course-project-summary.md`. The page was read in Chrome on 2026-12-13.
  - Done when: the user has reviewed the roadmap.

## Phase B: Business case (12 pts)
- [x] **S5-01 Problem and user** (Both). DONE 2026-12-13, text approved by the user.
  - README section "The problem and the user", before the stage table. The opening paragraph no longer repeats it and links to it.
  - User's choices: the persona is an EHS specialist at a mid-size plant in Ukraine or the EU, with shift staff as the second user; the persona and today's workflow are said openly to be our assumption (no interviews).
  - What hurts, each point checkable in the repo:
    - the D067 quote "readily accessible during each work shift" ((g)(8), chunk `D067-s-0032`);
    - 35 SDS with a median of 11 pages (4-45, 427 in all), in 9 languages;
    - the D066/D067 version pair (different dates in (j));
    - a wrong value is a safety problem.
  - No time or money figure yet; S5-02 adds the measured one.
  - `tests/test_readme.py` recomputes the corpus numbers from `data/manifest.csv` and checks the quote in the committed chunk. It failed when 427 was changed to 428.
  - `make test` (2809) and `make lint` pass. No paid calls.
  - A README section "The problem and the user":
    - the user, proposed: an EHS (environment, health and safety) or shift specialist at a plant with suppliers from several countries. The user approves or changes the persona;
    - what hurts: a parameter or rule is buried in long SDS, manuals and regulations in several languages, and a wrong answer is a safety problem;
    - how it is done now: opening PDFs and searching by hand, asking a colleague;
    - one number, only from S5-02 or from a cited public source.
  - Done when: the user has approved the section text.
- [x] **S5-02 Manual baseline and benefit metric** (Me + Claude). DONE 2026-12-14, reviewed by the user.
  - User's choices (decision 44 amended):
    - 10 fresh questions (B01-B10, `evals/benefit_set.toml`), drafted by Claude, with the answers hidden until after the timing (`make benefit-sheet`). `make benefit-check` grounds the labels and keeps them apart from the other eval sets; it found one wrong page in the draft.
    - A paid service run, not the existing files.
    - Eurostat's EU whole-economy labour cost (€34.9 per hour, 2025), at the ECB rate of 2026-12-11 (1.0820).
  - The user timed themselves on 2026-12-14 (a computer and Google Translate) in whole minutes; the key was renamed to `minutes`, the values kept. B06 and B07 were kept as written (one of two parts each). Spellings added after the answers were seen (user's choices, punctuation only): B04 "0.4мм", B03 "0 – 25 °C".
  - `make benefit-run` (run `20261214T193916Z`, 30 requests, $0.097, as the `demo` key after an image rebuild) and `make benefit` (free) write the REPORT.md section "Benefit: the assistant against a person". The README problem section quotes it.
  - Result: the person 8/10 correct with a source, median 5.0 min, $3.21 per answer; the service 27/30, median 8.8 s, $0.0032. The service's misses: two false "not in the documents" (search missed the section: B02, B04) and one failed citation check (B08).
  - `evals/bench.py` `stream_one` gained `keep_text` (off for the benchmark). No answer-path file changed, so the S4-21 runs stay the final version.
  - `make test` (2837) and `make lint` pass. Rules in `docs/METRICS.md` ("Benefit (stage 5)").
  - Claude picks about 10 answerable test-set questions (en, uk, de and one more language) before any timing, and writes `evals/manual_baseline.toml` with empty fields (question ID, seconds, found, document and section used).
  - The user answers each question by hand from the PDFs in `data/raw/` and records the time (decision 44). Claude does not fill in any time.
  - `make benefit` (free, no model call) reads the manual times, the newest committed bench run and the final eval run, and writes a generated "Benefit" block into REPORT.md:
    - correct with a source: the test-set result (18/24 on the final version);
    - answer time: the user's median against the service's sequential p50, on the same questions;
    - cost: the service cost per request against the human cost per answer at the cited wage in `config.toml` (`[benefit]`, with the source URL and the date it was checked).
  - n is stated, and nothing is extrapolated to a year or a plant.
  - Unit tests with hand-counted values.
  - Done when: the user has timed every question, `make benefit` reproduces the table, and `make test` and `make lint` pass.
- [x] **S5-03 Why AI, not a simpler tool** (Claude). DONE 2026-12-14, text approved by the user.
  - README section "Why AI, and not a simpler tool", after the stage table (S5-04 reorders the top). Existing results only (user's choice: no new retrieval run, so keyword search across languages is said to be unmeasured).
  - Keyword search: BM25 alone 9/15 in the top 5 (MRR@10 0.460) against hybrid + rerank 13/15 (0.628); example R08, where the answering chunk shares only "зберігати" with the question (word endings, no stemming).
  - Languages: 6 of 18 test questions with a source are cross-language, 4/6 passed against 8/12; benefit 5 of 10, 13/15 answers right against 14/15. All 4 same-language test misses were score-gate refusals.
  - "Not in the documents": 6/6 unanswerable refused, 5/18 answerable refused too; benefit B02, B04 false refusals; the agent answered A07 from general knowledge 3/3.
  - Registry as the rules table: of 28 questions with a source, 4 ask for a field; 3 answered right (T01, T02, B01), T12 not ("None" stored as null = "not stated"). Classification drafted by Claude, reviewed by the user. A FAQ is not measured.
  - `tests/test_readme.py` (4 new tests) recomputes every number; 9 mutated numbers each failed. `make test` (2841) and `make lint` pass. No paid calls.
  - A README section that answers "why not site search, a FAQ or a rules table", with existing measurements only:
    - keyword search alone (BM25, a stand-in for site search) against hybrid + rerank, from `evals/results/retrieval.md`;
    - questions in 9 languages, and documents that answer in another language than the question;
    - "not in the documents" for unanswerable questions (test set, final version);
    - the stage 1 registry as the "rules table": what its 9 fields answer directly (the agent already uses it through MCP), and what needs the documents.
  - Honest where a table is enough (one product, one field), and what the model adds (free-text sections, several languages, a cited quote, a refusal).
  - Done when: every number links to its result file and the user has approved the text.

## Phase C: README and report (10 + 6 pts)
- [x] **S5-04 README for a 10-minute reader** (Claude, user reviews). DONE 2026-12-14, approved by the user.
  - User's choices: a summary on top, with the approved S5-03 text moved unchanged into "Why AI: the evidence"; the example is B07, run 2 of the benefit run (uk question, Polish SDS D003), copied unchanged.
  - New top: reading guide → problem → "Why AI" summary → "One question, one answer" → "Architecture: the layers" (moved up) → "Quick start" (moved up; the step list stays in Stage 4 as "What `make run` does") → "Example requests" → "Known limits (all stages)" (10 items, each linked). Below: the evidence, "How it was built: four stages" (the stage table), then the stage sections. Headings named by other files are unchanged.
  - Found: B07's "0,5 мм" claim shares the citation of the material line; the chunk holds the thickness, but no quote covers it. The citation check proves the quote, not the claim; this is in the example and the limits.
  - `tests/test_readme.py` (5 new): the top order, at most 2500 prose words on top (2278), the summary numbers from their sources, the example against the run file and chunk `D003-s-0015`, a link in every limit. 9 mutations each failed.
  - The five example requests were run once on the compose stack as `demo` (about $0.0065): miss then hit, a stream ending in one `done`, `input_blocked` with 0 model calls, a job 202 then `done` 2/2.
  - `make test` (2846) and `make lint` pass.
  - A new product-level top (decision 46): what it is → the problem and the user (S5-01) → why AI (S5-03) → one example request and answer → the layer diagram → the one-command run → example requests → limits.
  - "Known limits" collected from all stages in one short list, each with a link to its detail.
  - The stage sections stay below as details. Anchors quoted by other files and tests stay.
  - `tests/test_readme.py` covers the new sections and links.
  - Done when: `make test` and `make lint` pass, and the user has read the top part in 10 minutes or less.
- [x] **S5-05 One request through every layer** (Claude). DONE 2026-12-14.
  - User's choices: a paid script with a committed record (`make walkthrough`, `evals/walkthrough.py`, `[walkthrough]` in `config.toml`); a live fallback from a throwaway second API container (`docker compose run` on port 8001 with `MODEL_FAULTS=503`, `.env` and `compose.yaml` unchanged); the B07 question plus a made-up `shift@example.com`.
  - Run `20261214T205629Z` ($0.0114, the guard after minus before), in `evals/results/walkthrough/` with its 6 service traces (no chunk text, only masked text; the script refuses a record that holds the raw email):
    - B07 + email on the stream route: miss, 1 email masked, 2 tools, 2 model calls, citations `ok`, `done` at 10.07 s, $0.0024. The model saw `[EMAIL_1]` and said it has no address to send to;
    - the same again: hit in 4.4 ms, $0, steps 6-12 not run;
    - the job T02, T03, T05: 202, done 3/3, $0.0078;
    - B01 on the faulty container: the main model failed 4 times (503) in 14.02 s, gpt-6-luna answered, `fallback: true`, not cached, 21.67 s, $0.0012.
  - README section "One request through every layer", the first detail section (after "Known limits (all stages)"), linked from the architecture section and the reading guide: the 13 steps from the trace, the stream, the waterfall, the metrics the request moved, the hit, the job, the fallback, and what the run does not show.
  - `tests/test_readme.py` (2 new) checks every number, table row, waterfall line and metric line against the committed run; 11 mutated numbers each failed. `tests/test_walkthrough.py` (8). `make test` (2856) and `make lint` pass.
  - No answer-path file changed, so the S4-21 runs stay the final version.
  - A README section that follows one real request on the compose stack: API key, quota, cache miss, PII mask, input guardrail, the agent with its tools, the stream, the output check, the trace waterfall (`make trace-spans`) and the metrics it moved.
  - Then the same request again as a cache hit, and a job and a fallback from the `make run` samples (`scripts/service_run.py`).
  - Real output from one live run, with its cost.
  - Done when: the section exists with the output of that run, and its links pass `tests/test_readme.py`.
- [x] **S5-06 REPORT.md for the course project** (Both). DONE 2026-12-14, reviewed by the user.
  - User's choices: the S4-21 runs stay the final version, with the later commits explained (no re-run); the benefit misses are linked from the failure analysis, not a failure 5.
  - REPORT.md: title "Report: industrial documentation assistant (course project)", a product framing, "Where the course page's items are" (report sections and README sections), each stage's tag, a Benefit bullet first in "Results at a glance", "four sections are generated", and the benefit run's commit (685288c) in the setup.
  - "Which code these runs measured" now names S4-22, S4-26, S5-02 and S5-05 (checked with `git diff-tree` per commit since 1bac432). S4-26 changes only the failure path of the model client.
  - Limits: a Benefit bullet, and the benefit questions under "Who wrote the cases". README layout line: "the final report (course project)".
  - `tests/test_stage4_report.py` (4 new, one extended): the framing and its links, the count of generated sections, the Benefit bullet against the generated table, the benefit run's commit and the commit list. 9 mutations each failed. `make benefit` leaves REPORT.md byte-identical. `make test` (2860) and `make lint` pass. No paid calls.
  - REPORT.md stays the final-version report (decision 45). It gets a course-project framing at the top, the "Benefit" block (S5-02), and a link to the earlier stage reports.
  - `tests/test_stage4_report.py` covers every new hand-written number.
  - Done when: `make test` passes and the user has reviewed the report.

## Phase D: Demo, slides and defence
- [ ] **S5-07 Demo script and backup** (Claude + Me). SKIPPED 2026-12-14 (user's choice): no pitch after the last lesson. The S5-05 walkthrough record stands in for the demo.
  - `make demo`: a paced, readable sequence on the running stack:
    - a streamed answer with a citation;
    - "not in the documents";
    - a blocked attack;
    - the trace waterfall of the first request;
    - a few lines of `/metrics`.
  - The user records the screen as a backup. Screenshots go to `course-materials/Stage5/` (gitignored).
  - Done when: `make demo` runs on a fresh `docker compose up`, and the user has the backup recording.
- [x] **S5-08 Slides** (Claude). DONE 2026-12-14, approved and shared by the user.
  - Deck: https://claude.ai/artifact/WetF4stXJ9QYDt5xRCyBwW (11 slides: cover, problem, benefit, why AI, one answer, four requests, layers, stages, results, limits, sources). The user shared it; the README links it above the reading guide.
  - Every number on the slides was found by script in README.md, REPORT.md or a stage report; the one mismatch (a rounded "39 %") became 39.1 %. Not rendered here (no Playwright); the user looked through it.
  - `make test` (2860) and `make lint` pass. No paid calls.
  - Amended 2026-12-14 (user's choices): a summary that a reader goes through alone, in English, about 10 slides, each with a headline that states the point. The demo slide uses the S5-05 walkthrough record and the README example (no S5-07 screenshots).
  - A private HTML deck artifact (decision 48), about 8 slides:
    - the problem;
    - why AI;
    - the demo (with screenshots from S5-07 as the backup);
    - the layer diagram;
    - 2-3 results;
    - the limits;
    - an appendix of numbers for questions.
  - Every number comes from REPORT.md or the README.
  - The README links the deck. The user decides who can open it.
  - Done when: the user has approved the deck and the README link.
- [ ] **S5-09 Defence Q&A bank** (Claude, user reviews). SKIPPED 2026-12-14 (user's choice): no defence after the last lesson.
  - `course-materials/Stage5/defence-qa.md` (gitignored, decision 49): likely technical questions grouped by rubric item and stage. Each has a short answer, the number, and the file or test that proves it.
  - It includes the weak spots:
    - 20 clients at once: every search waits for one retriever (REPORT failure 2);
    - the "not in documents" metric is a proxy and undercounts;
    - the injection rules miss paraphrases, encodings and other languages;
    - the judge is the answer model (self-preference);
    - Claude drafted the test sets and the user reviewed them;
    - small n everywhere;
    - measured on an M4 Pro, not on a laptop CPU.
  - Done when: the user has reviewed it.
- [ ] **S5-10 Mock defence and small fixes** (Both). SKIPPED 2026-12-14 (user's choice): no defence after the last lesson.
  - Claude asks questions from S5-09 and new ones in chat; the user answers; Claude says what was missing.
  - Anything broken or unclear that this finds becomes its own small task. If it touches the answer path, both gates and `make bench` are re-run (decision 47).
  - Done when: the user says they are ready.

## Phase E: Hand-in
- [ ] **S5-11 Final README and clean-clone test** (Both). SKIPPED 2026-12-14 (user's choice): S4-24 ran the last clean clone, and S5-12 tags only a commit with green CI.
  - As in S4-24: clone `develop` from GitHub into an empty folder, new Docker volumes, `docker compose up`, the README `curl` example, then `make run` to exit 0. CI is green on the final commit.
  - Done when: the measured time and cost are in the README.
- [x] **S5-12 Submit** (Me). DONE 2026-12-14, ticked in the submit commit before the link was sent, as in S4-25, so that `main` = `develop` = the tag:
  - CI run 49399250580 on 52ff087 (S5-08) passed.
  - The README ("How it was built: four stages") and REPORT.md link the tag `course-project-submitted`. The tag is on this commit, and `main` is fast-forwarded to it (`git merge --ff-only`).
  - The user sends the public link https://github.com/Dmytro-Nosulich/factory-docs-assistant to the teacher.
  - Tag `course-project-submitted` on the final commit, `main` = `develop` = the tag. The README links the tag.
  - The user sends the public link before 17.12 23:59.
  - CI is green on the tagged commit. No CI run has passed since S5-00, and S5-02 and S5-05 added code after the S4-24 clean clone.
  - Done when: CI is green on the tagged commit, the user has sent the repo link, and `main` = `develop` = the tag.

## Stretch (no points; only after S5-12 is safe)
- [ ] One retriever per worker, or a pool, so 20 clients at once do not all wait for one search (REPORT failure 2)
- [ ] The stage 4 stretch items (Grafana dashboard, Langfuse, the agent gate in CI)

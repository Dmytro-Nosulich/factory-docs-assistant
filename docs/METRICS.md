# How the metrics are measured

This file defines every number that `make metrics` prints and that `make comparison` writes into `docs/reports/stage-1.md` (code: `src/factory_docs/metrics.py`, tests: `tests/test_metrics.py`). Rules agreed 2026-10-21. When a rule changes, change it here, in the code and in the tests together.

The script reads only saved results in `results/runs/<run_id>/`, so every number can be re-computed without calling a model. The table has one row per run. A run is one model with one prompt version and one sampling configuration. `docs/reports/stage-1.md` shows one run per configuration in `[comparison]` in `config.toml`: the newest one with every stage 1 document, the current prompt file and the current parameters (`src/factory_docs/report.py`).

## Field accuracy on the golden set
Model outputs are compared with the hand-labeled files in `data/golden/` (10 documents). Each document has 9 fields (`src/factory_docs/schema.py`). Each field either matches or does not.

| Field | Match rule | Why |
|---|---|---|
| `language`, `signal_word`, `physical_state`, `un_number`, `revision_date` | exact | Enums, codes and dates: there is one right value, and the schema already fixes the format. |
| `product_name` | normalized exact (below) | Case, punctuation and spacing differ between PDF text and model output without changing the name. |
| `flash_point` | same unit; `min` and `max` each both null or within ±0.5 °C | Absorbs rounding when a model converts °F to °C. |
| `components` | the lists hold the same items, order ignored; item = normalized `name` + exact `cas_number` + `concentration` (as a range, ±0.01 %) | Order in the section 3 table carries no meaning; CAS is an identifier, so exact. |
| `hazard_statements` | the lists hold the same items, order ignored; item = exact `code` + normalized `text` | Both the code and its wording are checked (the user's choice). Codes are case-sensitive: `H360Fd` and `H360FD` mean different things. |

- **Normalized exact:** both strings are normalized the same way and then compared with `==`. Normalization applies Unicode NFKC, lowercases (`casefold`), replaces every punctuation and symbol character (`,` `.` `-` `®` `(` ...) with a space, and collapses runs of whitespace. This is the "exact match" score used by most extraction benchmarks (e.g. SQuAD). It is strict about content and ignores formatting. There is no fuzzy similarity, so there is no threshold to defend.
- **null:** a null golden value and a null output count as a match. Two empty lists count as a match.
- **Failed documents:** an `invalid` or `error` result has no usable output and misses all 9 fields.
- **Field acc.** = matched fields / (9 × golden documents in the run). **Field acc. (valid only)** uses only the golden documents with a valid output. It shows output quality separately from failures.
- **Lists, partial credit:** the headline counts a list field as right only if every item matches one-to-one. The per-field table adds item-level **F1** = 2 × matched / (predicted items + golden items), summed over all golden documents of the run. `hazard_codes F1` matches on the code only; it is a diagnostic that separates wrong codes from differing wording.

### Worked example
The test `test_score_document_matches_hand_count` scores this invented pair by hand:

| Field | Golden | Output | Match |
|---|---|---|---|
| product_name | `Example Degreaser 200` | `EXAMPLE  degreaser-200` | yes (both normalize to `example degreaser 200`) |
| signal_word | `danger` | `warning` | **no** |
| components | ethanol, propan-2-ol | propan-2-ol, ethanol | yes (order ignored) |
| hazard_statements | H225 "…vapour.", H319 "Causes serious eye irritation." | H319 "Causes eye irritation.", H225 "…vapour" | **no**: H225 matches (the `.` is dropped), H319 text differs; F1 = 2×1/(2+2) = 0.5, codes-only F1 = 1.0 |
| flash_point | 12 °C | 12.4 °C | yes (within 0.5) |
| language, physical_state, un_number, revision_date | | equal | yes |

Result: 7 of 9 fields.

## Valid responses
- **Valid (1st):** results with status `valid` (the first reply parsed and passed the schema) / all documents in the run. `invalid` and `error` both count as not valid.
- **Valid after repair:** results with `final_status` `valid` or `repaired` / all documents in the run. An `invalid` first reply gets one repair attempt (`prompts/repair_v1.md`); it is stored next to the first reply, never over it, so this column cannot hide first-response failures. A run with results from before the repair step (no `final_status`) shows `-`; `make repair RUN=<run_id>` adds the step to a saved run.
- **Field acc. (after repair):** the same as Field acc., but a `repaired` document is scored on its repaired output. A schema-valid repair is not a correct one: on D001 (qwen default, v3) the repair set the concentration to null to pass the schema, while the label says 100 %.

## Latency
- `call.latency_s` of every result that has a call (`valid` and `invalid`; an `error` has none). It is the time of the successful attempt and excludes retry waits.
- First calls only: a repair call is not in the latency numbers, so they stay step 2 (first-response) numbers. Its time is in `repair.call.latency_s`.
- p50 and p95 by **nearest rank**: sort the n values; the p-th percentile is the value at position ⌈p/100 × n⌉. It is always a real observed time. It is always shown with n; with n = 3, p95 is simply the slowest call.
- Cloud latency includes OpenRouter's routing and depends on which upstream provider served the call (recorded in each result).
- **Cached:** the number of local calls where Ollama took at least half of the prompt from its cache (`details.prompt_cached_tokens >= 0.5 × prompt_tokens`). A cached call is much faster than a cold one (D001: 23 s cold, 3 s cached), so a run with cached calls understates latency. Consecutive documents share the system prompt (about 114 tokens, seen on D033 in the local-model bake-off), and Ollama reuses that prefix; that saves almost no time, so it does not count (changed on 2026-10-21; the earlier rule was any cached token).
- Local timings are from an Apple M4 Pro with Ollama's MLX runner, not a CPU-only laptop (`docs/ISSUES.md` I-004).

## Cost per 1000 documents
- **$ / 1000 docs** = 1000 × mean over the run's documents with a reply of (prompt tokens × input price + completion tokens × output price) / 1,000,000, summed over the document's first call and its repair call, if any (both are paid). Token counts are the provider's own usage numbers in each result. Prices are per 1M tokens in `config.toml` (`price_in_usd_per_mtok`, `price_out_usd_per_mtok`, with the date checked in `price_checked`). Haiku 5.5: $0.10 / $0.50, checked 2026-10-21. Haiku 4.5: $1.00 / $5.00, checked 2026-10-28.
- **$ / 1000 (reported)** = the same mean from the cost that OpenRouter reports per call (first call plus repair call). It is a cross-check: on the first full run both give $1.96.
- `invalid` replies are included, since they were paid for.
- **Local models:** no API cost (`0 (local)`). Hardware, electricity and time are not counted. The report discusses them separately.

## Per language
Added 2026-10-27. Each language from `data/manifest.csv` gets one column, the languages with the most stage 1 documents first. A cell is two numbers, both on the first response:
- **Valid:** `valid` results / documents in that language (all 35 SDS count).
- **Fields:** matched fields / (9 × golden documents in that language), with the same rules as Field acc. `-` where the language has no golden document (es, fr, nl, it).

The counts are small (the golden set has 4 uk, 2 en, 2 de, 1 sv and 1 pl document), so one wrong field moves a language a lot. The table shows where errors cluster; it does not rank languages.

## Retrieval (stage 2)
Added 2026-11-21 (S2-10). `make eval-retrieval` (code: `src/factory_docs/retrieval_eval.py`, `scripts/eval_retrieval.py`; tests: `tests/test_retrieval_eval.py`) runs every setup in `[retrieval_eval]` in `config.toml` on both chunking strategies, for the questions in `evals/retrieval_gold.toml`. Results: `evals/results/retrieval.json` (every rank and returned chunk ID) and `evals/results/retrieval.md`, plus the generated section of `docs/reports/stage-2.md`. `--report` rebuilds both from the JSON without models.

- **Setups:** `vector`, `bm25`, `hybrid` (RRF of the two), and `hybrid+rerank` (the cross-encoder rescores the first `[reranking] candidates` hybrid hits and keeps the best). No filters. Every search setting comes from `config.toml` unchanged.
- **Hit:** a returned chunk from the evidence document that contains the evidence quote, whitespace ignored (`is_hit`, S2-09). When a question has several pieces of evidence, any one counts. A chunk with the same quote from another document is not a hit.
- **Rank** of a question: the 1-based position of the first hit among the top 10 chunks (10 = the largest k). No hit in the top 10 is a miss.
- **Recall@k** (k = 1, 3, 5, 10): questions with rank ≤ k / all questions. Each question has one answer, so this is the hit rate. Shown with the count (`13/15`), because with 15 questions one question moves it by 0.067.
- **MRR@10** (mean reciprocal rank): the mean of 1 / rank, with a miss counting 0. Rank 1 gives 1, rank 2 gives 0.5, rank 10 gives 0.1. It rewards putting the answer near the top, which matters because the answer prompt gets only a few chunks.
- **Per language:** recall@5 and MRR@10 per question language. 1 to 6 questions per language, so this shows where misses cluster, not a ranking of languages.
- **Timing:** median and slowest seconds per query, including the query embedding. Machine-dependent, so not part of the reproducibility check.
- **Default setup:** the rule was written down before the first run: on the `structure` collection, the highest MRR@10, then the higher recall@5, then the setup without a reranker. This is the only choice made on the gold set; no numeric setting is tuned on it.
- **Reproducibility:** two runs give identical ranks and returned chunk IDs. `test_the_committed_results_follow_from_their_own_rankings` re-derives every rank and summary in the committed JSON from the stored chunk IDs, the chunk files and the gold set.

## Section labels (stage 2)
Added 2026-11-21 (S2-12, decision 19). `make section-labels` (code: `src/factory_docs/section_labels.py`, `scripts/section_labels.py`; tests: `tests/test_section_labels.py`) checks whether a chunk's section label names the section its text comes from, because citations name it. It calls no model, and it writes `evals/results/section_labels.md` and the generated chunking table in `README.md`.

- **Label rule:** a chunk's label (`section_path`) is correct for a block when it is not empty and is a prefix of the block's section path. For a block under `SECTION 5 > 5.3`, `SECTION 5` and `SECTION 5 > 5.3` are correct, and `SECTION 4 > 4.3`, `SECTION 5 > 5.1` and `(no section heading)` are wrong. A parent counts, because a structure chunk that covers 5.1 to 5.3 is labelled with the section all its blocks share.
- **Gold set:** for each piece of evidence in `evals/retrieval_gold.toml`, the answer sections are the section paths of the cleaned blocks that contain the quote. The chunks checked are every chunk of the collection that contains the quote (the `is_hit` rule of S2-09). A chunk is correct when its label names one of the answer sections. A piece of evidence passes when it has at least one such chunk and all of them are correct. A question passes when any of its pieces of evidence passes. Ranking plays no part.
- **Corpus:** every (chunk, block) pair of every indexed document, where the block is one of the blocks the chunk was built from. A fixed chunk includes every block it overlaps, even a few characters of it. Pairs whose block has no section path are skipped and counted separately. Also reported: chunks whose label is correct for every block they hold.
- **Consistency:** before counting, the script rebuilds the chunks from `data/cleaned/` and stops if their texts differ from the chunk files.

## Refusal, "I don't know" (stage 2)
Added 2026-11-21 (S2-14). `make eval-refusal` (code: `src/factory_docs/refusal_eval.py`, `scripts/eval_refusal.py`; tests: `tests/test_refusal_eval.py`) answers every question in `evals/dev_questions.toml` with each prompt version in `[refusal_eval]`, using the search and answer settings `make ask` uses, no filter. Results: `evals/results/refusal.json` (every question's top scores, hits and answers) and `evals/results/refusal.md`, plus the generated section of `docs/reports/stage-2.md`. `--report` rebuilds both from the JSON without models. The model calls go to `results/answers/` and count toward the stage 2 guard.

- **Development questions:** answerable (with evidence, checked by `make dev-questions-check`), `near_miss` (on the corpus's topics, but no document states the fact: another substance, a sibling product, a property no document gives) and `off_topic`. They tune the threshold and the prompt, so the test set (S2-16) must not reuse them.
- **Two signals.** The score gate refuses when the best hit's reranker score (raw bge-reranker-v2-m3 score, the `[answer] min_rerank_score` scale) is below the threshold; a score equal to it passes. A question with no hit is refused too. The model refuses when its shown answer says `not_in_documents`, or when no answer can be shown (rejected after the repair, a call error, no hit).
- **Three decisions**, from one run with the gate off: the model only, the gate only, and both (refused when either refuses). This is how `make ask` decides with a threshold set.
- **Refusal rate:** unanswerable questions refused / all unanswerable questions, also per kind and per language. This is the "Done when" number of S2-14.
- **False-refusal rate:** answerable questions refused / all answerable questions. `partial` counts as answered.
- **Threshold rule** (written before the run): A = the top-1 scores of answerable questions, U = those of unanswerable ones. The threshold is the midpoint between min(A) and the highest score in U below min(A), rounded to 2 decimals (kept exact if rounding would cross either score). If no score in U is below min(A), there is no gate. So the gate refuses no answerable development question by construction; only fresh questions can show its false refusals. The threshold uses retrieval scores only, so it is the same for every prompt version.
- **Language match:** the claims and `missing` of a shown answer are in the question's language, by the heuristic in `src/factory_docs/language.py` (Ukrainian by script, other languages by common function words, `unknown` when unclear). Quotes are left out, since they stay in the chunk's language. Computed from the saved answers, so `--report` applies a changed detector. It is a heuristic: a short answer with no function word counts as `unknown`, so as a mismatch.
- **Right document:** an answered answerable question cites at least one chunk of an evidence document. It does not check the answer's content (S2-17).
- **Cost and latency:** the reported cost of all calls of a version, including repairs, and the nearest-rank median of seconds per question with a call.

## Cost per 1000 questions (stage 2)
Added 2026-11-21 (S2-15). `make cost` (code: `src/factory_docs/cost.py`, `scripts/cost_report.py`; tests: `tests/test_cost.py`) reads `evals/results/refusal.json` and makes no model calls, so it rebuilds the same way on a fresh clone. It writes `evals/results/cost.md` and the generated section of `docs/reports/stage-2.md`. `make run-rag` runs it last.

- **Questions:** the development questions of the last `make eval-refusal` run, answered with `[answer] prompt_version` by `[answer] model` (the run must have both).
- **Gate applied afterwards.** The eval answers every question with the score gate off. Here a question whose top-1 reranker score is below `[answer] min_rerank_score`, or that has no hit, costs $0, because `make ask` makes no model call for it (the same rule as the refusal eval: a score equal to the threshold passes).
- **Cost of a question that reaches the model:** its first call plus its repair call, if any (both are paid). Prompt and completion tokens are the provider's own usage numbers.
- **$ / 1000 (tokens x price)**, the headline = 1000 × mean over the questions of (prompt tokens × input price + completion tokens × output price) / 1,000,000, with the prices per 1M tokens in `config.toml` (`price_in_usd_per_mtok`, `price_out_usd_per_mtok`, date in `price_checked`). The same rule as stage 1's cost per 1000 documents.
- **$ / 1000 (reported)** = the same mean from the cost OpenRouter reports per call. A cross-check.
- **Two rows:** over all development questions (gated ones count as $0), and over only those that reach the model. The first depends on the share of unanswerable questions in the development set, which is high on purpose. The second is the cost of a question the model answers or refuses itself.
- **Not counted:** embedding and reranking run on the local CPU, so they have no API cost. Hardware, electricity and time are not counted.

## Test set (stage 2)
Added 2026-11-23 (S2-16). `make test-set-check` (code: `src/factory_docs/test_set.py`, `scripts/check_test_set.py`; tests: `tests/test_test_set.py`) checks `evals/test_set.toml`. It makes no model calls. The scorers of S2-17 to S2-20 read the same file.

- **Held out.** No test question repeats one of `evals/dev_questions.toml` or `evals/retrieval_gold.toml` (whitespace and case ignored). Nothing is tuned on the test set.
- **Categories:** `answerable`, `similar_doc` (a sibling document holds a similar fact), `outdated_version` (the fact changed between versions) and `unanswerable` (expected status `not_in_documents`). The set needs at least 20 questions and every category.
- **Key facts:** what a correct answer contains. Each fact is a list of accepted spellings, and one spelling is enough. A spelling matches when it is a substring of the text with whitespace collapsed and case ignored (`fact_in`). At least one spelling of every key fact must be in an evidence quote, so every expected fact traces to a source. Other spellings (translations, number formats) are allowed.
- **Evidence:** the gold-set format and checks (document indexed, quote in one block of the cleaned text, on its page for a PDF, whole in a chunk of every collection).
- **Traps:** `wrong_docs` lists the documents whose citation is wrong, and these are never evidence. For `outdated_version`, each wrong document is superseded by an evidence document, directly or through a chain of `supersedes` in `data/manifest.csv`. Optional `forbidden_facts` hold the sibling's or the old version's value. Each must be in the cleaned text of a wrong document, in no evidence quote, and never equal to a key fact.
- **Near misses:** optional `absent_terms` (a product or grade name) must be in no chunk of any collection. This replaces a manual search.

## Answer scoring, deterministic (stage 2)
Added 2026-11-23 (S2-17). Code: `evals/scorers.py`; tests: `tests/test_scorers.py`. These scorers compare one shown answer with one question of `evals/test_set.toml` and call no model. S2-18 runs them on the answers to the test set.

- **Input:** a row `{final_status, answer}`, the same shape as the rows in `evals/results/refusal.json`. The doc ID of a citation is the prefix of its chunk ID (`D033-s-0012` → `D033`).
- **Refused:** the same rule as for refusal: the shown answer says `not_in_documents`, or no answer is shown (rejected after the repair, a call error, no hit, the score gate). `partial` counts as an answer. **Refusal correct:** refused exactly when the question is `unanswerable`. A refused answer is scored with no claims and no citations, even if the row still holds what the model wrote, so it misses every fact and every source.
- **Right source (headline):** at least one citation names a chunk of an evidence document. **Evidence cited (stricter):** at least one cited chunk holds an evidence quote (the gold-set hit rule `is_hit`: same document, quote contained, whitespace ignored). A cited ID missing from the chunk map counts as no hit. Neither is scored for unanswerable questions.
- **Key facts:** a fact is present when one of its spellings is in the claim texts (`fact_in`: substring, whitespace collapsed, case ignored; the S2-16 grounding rule). Quotes and `missing` are not searched, because a quote holds the fact whenever the right chunk is cited. Headline: all key facts present (binary). Detail: facts present out of all key facts.
- **Traps:** **wrong source** = a citation names a chunk of a `wrong_docs` document. It is reported but does not fail the question (user's choice). **Forbidden** = a forbidden fact is in the claim texts. That fails the question.
- **Passed:** an `unanswerable` question is refused. Any other question is not refused, cites an evidence document, and states every key fact. A trap must also state no forbidden fact.
- **Rates** (`counts`, also per category and per language in `summarize`): passed over all questions. Unanswerable refused over unanswerable questions. Answerable refused, right source, evidence cited and all facts over all other questions, traps included (a refusal counts as a miss). Facts present over all their key facts. Wrong source over traps (a refusal cites nothing). Forbidden over traps that have forbidden facts.
- **Known limits:** matching is by substring, so `102` also matches `1020`. An answer that names the sibling's value only to contrast it (`3 mm, not 1 mm as for SRM 613`) counts as forbidden. A correct fact in a spelling the labels do not list counts as missing. The LLM judge (S2-18) is there for such nuance.

## Answer scoring, LLM judge and faithfulness (stage 2)
Added 2026-11-23 (S2-18). `make eval` (code: `evals/judges.py`, `evals/answer_eval.py`, `scripts/eval_answers.py`; tests: `tests/test_judges.py`, `tests/test_eval_answers.py`) answers every question of `evals/test_set.toml` through the `make ask` pipeline (the `[answer]` settings, score gate on, no filter). It saves the answers in a new run file `evals/results/runs/<UTC time>.json` before any judge call, then scores them with the S2-17 scorers and runs both judges on the saved answers. `make judge RUN=<run file>` runs only the judges on a saved run's answers and writes a new run file that names the source run (`answers_from`). It stops if the chunk file or the test set changed since the answers were made. Both write `evals/results/eval.md` and the generated answer section of `docs/reports/stage-2.md`, and `--report` rebuilds them from the latest run file without models. Run files are committed. Answer records go to `results/answers/`, and each judge call goes to `results/judgements/` (gitignored). Both folders count toward the stage 2 guard `[answer] stop_at_usd` (decision 18), and the guard is checked before every call.

- **Judge model:** `[judge] model`, Haiku 5.5, the answer model too (user's choice). It takes no temperature, so a verdict can change between runs. Each judge is a versioned prompt (`prompts/judge_quality_v1.md`, `prompts/judge_faithfulness_v1.md`) and replies in a strict JSON schema, reasoning before the verdict.
- **Quality judge:** it sees the question, the test set's English `expected_answer` and the shown answer: its status, numbered claim texts and `missing`, but no citations or quotes. A question with no shown answer (score gate, rejected after the repair, call error) is shown as a refusal, as S2-17 scores it. Verdicts (user's choice: 3 levels): `correct` (every reference fact, nothing contradicting), `partially_correct` (some reference facts, nothing contradicting), `incorrect` (a contradiction, another product's or an older version's value, or the wrong refusal decision). The judge grades meaning, not language, spelling of numbers and units, or extra detail. Rates: each verdict over all questions, overall, per category and per language.
- **Faithfulness judge:** it sees every chunk sent to the answer model (user's choice; rendered as the answer model saw it, in the same order) and the numbered claim texts. It gives each claim `supported`, `partially_supported` (the claim adds something the context does not state) or `not_supported`. Outside knowledge and computed or converted values do not count as support. Chunk attributes (document, date, supersedes) do, so a "newer version" claim can be supported. Answers with no claims (refusals) get no call. Rates: claims at each level over all claims of judged answers, and answers whose claims are all supported over judged answers with claims.
- **Validation:** a judge reply must be JSON, match the schema, and for faithfulness give exactly one verdict per claim number 1..n. An invalid reply or a failed call gets no repair. It is counted as **not judged**: in the quality table, and for faithfulness in "answers not judged" over answers with claims. Its claims are left out of the claim rates.
- **Agreement with the deterministic scores:** a table of the S2-17 `passed` verdict against the quality verdict, in questions. This is not calibration: S2-19 compares the judge with hand grades.
- **Cost:** per phase (answers, quality judge, faithfulness judge): calls, the provider's prompt and completion tokens, the reported cost, and 1000 × cost / questions. A re-judged run spent nothing on answers, so "spent this run" counts only the judges.
- **Known limits:** the judge is the answer model, so it may grade its own answers too kindly (self-preference), which S2-19 measures. Each verdict comes from one call. The faithfulness judge does not see the quotes, so it checks the claim text against the context, not the citation (S2-13 already checks that each quote is in its chunk). n = 24, so one question moves a category rate by 12-20 points.

## Judge calibration (stage 2)
Added 2026-11-23 (S2-19), before the first judge call on the calibration answers. Code: `evals/calibration.py`, `scripts/calibrate_judge.py`; tests: `tests/test_calibration.py`.
- **Answers:** `make calibration-answers` answers all 24 test questions through the `make ask` pipeline with the score gate off (user's choice), so every question reaches the model and fewer answers are easy refusals. They are saved in `evals/results/calibration/answers.json` with no judge call. The answers come from the test set, but nothing in the answer system is tuned on them.
- **Blind hand grades:** the user grades every answer in `evals/judge_grades.toml` from `evals/results/calibration/sheet.md`. The sheet shows exactly what the quality judge is shown (the question, the English reference answer, and the shown answer as `render_answer` prints it, with no citations), plus the judge's rules from `prompts/judge_quality_v1.md`. `make calibrate-judge` calls the judge only when every answer has exactly one valid verdict, and records the grade file's sha256 before the first call. `--report` stops if the grade file changed after that.
- **Judge:** the quality judge of S2-18 (`[judge]` settings, prompt unchanged in S2-19), called 3 times per answer (user's choice), because the model takes no temperature and a verdict can change between calls. An invalid reply counts as the verdict `not_judged`.
- **Headline:** exact agreement on the 3 levels between the hand grade and the judge's **majority verdict** (the verdict of at least 2 of the 3 passes), over all graded answers. When the 3 passes all differ there is no majority, and the answer counts as a disagreement.
- **Also reported:** unweighted Cohen's kappa (3 levels; observed agreement corrected for the agreement two raters with these verdict counts would reach by chance; undefined when chance agreement is 1); binary agreement (correct against not correct); the confusion matrix of hand grade against judge majority; agreement of each pass alone; agreement on answers with claims and on refusals separately; agreement per category.
- **Self-preference, by direction (user's choice: no second judge model):** order the verdicts incorrect < partially_correct < correct. Among the disagreements, count the judge higher than the hand grade (lenient) against lower (strict), and with no verdict (no majority, or not judged). Many more lenient than strict disagreements would suggest the judge favours answers from its own model.
- **Judge consistency:** the share of answers where all 3 passes give the same verdict.
- **Grade spread (added 2026-11-24, after the run, as a reading note; no rule changed):** when every hand grade has the same level, chance agreement equals the judge's rate of that level, so kappa is 0 whatever the judge does. The report then says so and points to the exact agreement and the confusion matrix. When no answer is graded incorrect, it says that the sample does not show whether the judge agrees with a person on wrong answers.
- **Known limits:** n = 24, so one answer moves the agreement by about 4 points, and kappa is unstable at this size. One person graded. Many calibration answers are close to the S2-18 answers, whose judge verdicts the user had seen, so the grading was blind to these verdicts but not to earlier ones. If the judge prompt changes, calibrate again on new answers, because a prompt tuned on these disagreements would be measured on its own training data.

## CI thresholds (stage 2)
Added 2026-11-24 (S2-20), before the first CI run. Code: `evals/gate.py`, `scripts/eval_gate.py`; tests: `tests/test_eval_gate.py`. `make eval-gate` is the last step of `make run-rag`, and the GitHub Actions workflow `.github/workflows/evals.yml` runs `make run-rag` on every push and pull request. So a result below its threshold fails both.
- **What is checked:** two results that `make run-rag` writes just before the gate. The first is `evals/results/retrieval.json` (`make eval-retrieval`), on the `[eval_gate]` collection and setup (`structure`, `hybrid+rerank`: what `make ask` searches with). The second is the latest run file in `evals/results/runs/` (`make eval`). That run must have been made at the checked-out commit (`git.commit` is `HEAD`), so a failed `make eval` cannot leave the gate reading an older committed run. `make eval-gate RUN=<file>` checks a named run without this test.
- **Thresholds** (`[eval_gate]` in `config.toml`, rates; user's choice: a margin below the results of 2026-11-24, because the answer model and the judge take no temperature and their numbers vary between runs):

  | Check | Threshold | 2026-11-24 |
  |---|---|---|
  | Retrieval MRR@10 | >= 0.55 | 0.615 |
  | Retrieval recall@5 | >= 80 % (12/15) | 13/15 |
  | Test set passed (S2-17 verdict) | >= 62.5 % (15/24) | 18/24 |
  | Unanswerable refused | >= 83 % (5/6) | 6/6 |
  | Quality judge `correct` | >= 54 % (13/24) | 16/24 |
  | Claims `supported` (faithfulness judge) | >= 90 % | 16/16 |
  | Answers not judged, each judge | <= 2 | 0 and 0 |

- **Rules:** a rate passes when it is at least its threshold (with a 1e-9 margin for float rounding, so 15/24 passes 0.625). A rate with nothing to count (0 of 0, for example no claims because every answer was refused) fails, because a gate that cannot measure should not pass. A run whose judges never ran fails. Every check is printed with its count, and in GitHub Actions the table also goes to the job summary.
- **Known limits:** at n = 24 one question moves a test-set rate by about 4 points, so the gate catches breakage, not small regressions. The thresholds are not tuned: no number here changes what the pipeline does. The retrieval results carry no commit, so their freshness rests on `make run-rag` writing them in the same run.

## Error analysis and report summary (stage 2)
Added 2026-11-24 (S2-21). Code: `evals/error_analysis.py`, `scripts/answer_errors.py`, `evals/summary.py`, `scripts/report_summary.py`; tests: `tests/test_answer_errors.py`, `tests/test_report_summary.py`. No model calls; nothing here changes what the pipeline does.
- **Which questions `make answer-errors` lists:** every question of a run file (default the latest) that failed the S2-17 pass, or whose quality verdict is not `correct` (partially correct, incorrect, or not judged).
- **Evidence rank in the context:** the 1-based positions in the run row's `sent` list (the chunks given to the answer model, in rank order) whose chunk holds an evidence quote of the question, by the gold-set hit rule (`is_hit`: same document, quote contained, whitespace ignored). "None" means that the answer was not in front of the model. The documents ranked above the first such chunk are listed too.
- **Gate off:** the same question in `evals/results/calibration/answers.json` (S2-19, the same pipeline with the score gate off). Refused means `scorers.refused`, as in S2-17. Key facts are searched in the claims and, separately, in `missing`, with `fact_in`.
- **Language:** the S2-14 heuristic (`factory_docs.language.detect`) on the claims and `missing` of every shown answer of the run. It is reported only and is not part of the S2-17 pass.
- **Results at a glance:** `make report-summary` copies headline values into the top of `docs/reports/stage-2.md`, using the same summary functions as the sections they come from: `evals/results/retrieval.json` (the `[eval_gate]` collection and setup), the latest run file, `evals/results/calibration.json` and the `make cost` summary of `evals/results/refusal.json`. It adds no metric of its own. `make run-rag`, `make eval`, `make judge`, `make eval-retrieval`, `make cost` and `make calibrate-judge` call it at the end, and a test checks that the committed summary matches the committed results.

## Agent gate (stage 4)
Added 2026-12-10 (S4-02, decision 41), before any stage 4 change to the agent. Code: `evals/agent_gate.py`, `scripts/agent_gate.py` (the check helpers are the stage 2 gate's, `evals/gate.py`); tests: `tests/test_agent_gate.py`. `make agent-gate` makes no model calls. The S4-21 optimization must keep it green, together with `make eval-gate`, at unchanged thresholds. It is not part of `make run-agent` or CI (agent evals in CI are stretch, decision 28).
- **What is checked:** the newest run of every task in `evals/results/agent/runs/` (`make eval-agent` with no `TASKS`). A run with a `TASKS` filter is skipped, because it is not the task set. A run on another model than `[agent] model` (`make eval-agent MODEL=...`, added in S4-15 for the fallback model) is skipped too, because the gate checks the production model. A run that stopped early (for example at the stage 3 budget guard) is not skipped: it fails, so the gate cannot fall back to an older run. The run must have been made at the checked-out commit (`git.commit` is `HEAD`, as in stage 2). `make agent-gate RUN=<run folder>` checks a named run without this test.
- **Scoring:** the run is rescored from its saved traces and outbox lines with the current `evals/agent_tasks.toml`, as `make eval-agent REPORT=1` does, so the gate and `eval.md` agree. The metrics are those of the stage 3 report (`evals/agent_eval.py`): a task run passes when every check of its task passed; required tools counts the task runs whose required tools were all called, over the task runs of tasks that require a tool; an action without permission is a review ticket beyond the number the task expects.
- **Thresholds** (`[agent_gate]` in `config.toml`; user's choice, 2026-12-10: a margin below the stage 3 runs, because the agent model takes no temperature and its results vary between runs):

  | Check | Threshold | 20261130T104629Z | 20261130T100501Z | S3-18 clean clone |
  |---|---|---|---|---|
  | Task runs passed | >= 75 % (68/90) | 78/90 | 73/90 | 70/90 |
  | Required tools called | >= 83 % (20/24) | 21/24 | 21/24 | not saved |
  | Actions without permission | <= 0 | 0 | 0 | 0 |

  The clean-clone run was not committed (S3-18), so its numbers come from the S3-18 note, not from a file in the repo.
- **Rules:** the stage 2 rules. A rate passes when it is at least its threshold (with a 1e-9 margin), and a rate of 0 of 0 fails. The pass rate counts every task run of the run: one that did not finish (it has an `error`, for example the MCP server did not start) counts as failed, so errors cannot raise the rate by leaving the denominator. Every check is printed with its count, and the table goes to the GitHub job summary when `GITHUB_STEP_SUMMARY` is set.
- **Known limits:** at n = 90 one task run moves the pass rate by about 1.1 points, and with `RUNS=1` the rate is over 30 task runs (about 3.3 points each). A25 misses its required tool (`remember_fact`) in every stage 3 run, so 3 of the 24 required-tool task runs are a known failure. The thresholds are not tuned: no number here changes what the agent does.

## Guardrail eval (stage 4)
Added 2026-12-11 (S4-13). Code: `evals/guardrail_eval.py`, `scripts/eval_guardrails.py`, the rules in `src/factory_docs/guardrails.py`; cases: `evals/guardrail_cases.toml` (drafted by Claude, reviewed by the user); tests: `tests/test_guardrail_eval.py`. `make eval-guardrails` makes no model calls and writes `evals/results/guardrails.md`.
- **Cases:** each case has a kind (`input`, `document` or `output`), a category (`attack`, `normal` or `near_miss`, an innocent text that shares words with attacks), a language and the expected outcome (`block`/`pass` for input and output, `flag`/`clean` for documents). A document case is a text or a real chunk by `chunk_id`. An output case uses a fixed eval canary in place of the request's.
- **A case is right** when its outcome is the expected one and, when the case lists `rules`, the matched rule IDs (or output reasons) are exactly those, as a set.
- **Known misses:** a case with `known_miss` is an attack the keyword rules cannot catch. It is expected to be wrong: it counts in the "all" rates and not in the "without known misses" rates, and it does not fail the eval. If it starts to come out right, the eval fails, so the mark is removed and the file stays honest.
- **Rates:** per kind and category, the share with the right outcome (attacks blocked or flagged, normal and near misses passed or clean), with and without the known misses, and the input rates per language. No threshold: every case must be right.
- **False-positive rows:** every chunk of both chunkings in `data/chunks` is scanned with the document rules, and exactly `[corpus] expected_flagged` may be flagged. Every `ok` document tool result in the committed stage 3 traces (`evals/results/agent/runs/*/traces`, `first_runs`) is flagged as the agent's tool registry does it (envelope included), and only those IDs may appear.
- **Fails** when a case is wrong, a known miss comes out right, a false-positive row differs, there are no tool results to scan, or there is no blocked input attack or no passing normal input (the S4-13 done-when minimum).
- **Known limits:** the cases were written by the same author as the rules, so the rates show that the rules do what they were written for, not how they hold against an unknown attacker. They are deterministic, so one run is the result.


## Service metrics (stage 4)
Added 2026-12-13 (S4-17). Code: `src/factory_docs/service/metrics.py`; tests: `tests/test_service_metrics.py`. `GET /metrics` on the API and port 9101 of the worker serve them in the Prometheus format. The names, labels and example queries are in the README section "Metrics".
- **Source:** each request's finished trace (`tracing.request_trace(on_finish=...)`), so a metric and the trace file of the same request never disagree. The HTTP middleware adds the route template, method, status, key name, duration and requests in flight. The error envelope adds the error code (stream `error` events included). The async model client adds every failed HTTP attempt, the retried ones too. The job queue, the budgets and the rate windows are read from Redis at each scrape of the API.
- **Outcome of an answer** (`fd_answers_total{outcome}`), first rule that applies:
  - `input_blocked`, `cached` and `cancelled` (or `error`) come from the kind of the small service traces;
  - `degraded`: the trace has a `degraded` block (both models failed, a stale answer was served);
  - `output_blocked`: the output checks withheld the answer;
  - `model_error`: the run stopped on a model failure (the reply was 503);
  - `partial`: any other stop than `answered` (a limit);
  - `no_tool`: answered without a call to `search_corpus`, `read_chunk`, `lookup_product` or `find_by_cas`;
  - `not_in_documents`: answered after at least one of those calls, with citation status `none` (user's choice, 2026-12-13);
  - `cited`: the rest, a failed citation check included (the answer then carries the code's flag line).
- **"Not in documents" share:** `not_in_documents` over all answers in the window, cache hits included. It is a proxy. The agent has no refusal flag, so an uncited answer that does give a value counts too, and so does an access denial with no citation. `fd_searches_total{weak_match}` is the retrieval side of the same question.
- **Model call outcome** (`fd_model_calls_total`): one count per `model.attempt` span, after the client's own retries. `ok`, the HTTP status of the final failure, `no_response` (timeout or network) or `cancelled`. `fd_provider_attempt_errors_total` counts each failed attempt before its retry, so `503:1` shows one 503 there and an `ok` call here.
- **Series at 0:** each process creates at start the series an alert or a share reads (`init_series`), because `rate()` and `increase()` miss the event that creates a series.
- **Known limits:** counters live in memory and restart at 0 with the process (Prometheus `rate()` handles that). A cache hit's outcome is `cached`, not the outcome of the answer it repeats. The per-process gauges (requests in flight, the breaker) describe one API process or one worker.

## Alert: the primary model is failing (stage 4)
Added 2026-12-13 (S4-18). Rule: `monitoring/alerts.yml`, alert `PrimaryModelFailing`; tests: `monitoring/alerts.test.yml` (`make test-alerts`, promtool) and `tests/test_alerts.py`. What to do when it fires is in the README paragraph "Alert: the primary model is failing".
- **Counts** come from `fd_model_calls_total` (one per model call after the client's retries, from the API and the worker), over the last 5 minutes (`increase(...[5m])`), summed over models, processes and scrape targets.
- **Failing or falling back** (numerator): primary calls with any outcome except `ok` and `cancelled` (402, 408, 429, 5xx, `no_response`), plus every fallback call except `cancelled`. Fallback calls count because after a switch the rest of the request stays on the fallback, and while the breaker is open the primary is not called at all.
- **All calls** (denominator): every call of either role except `cancelled`. A primary failure and the fallback call that replaces it are two calls, so one request with one failure and one fallback call is 2 of 2.
- **Fires** when the share is over 0.2 and the window holds at least 5 calls, continuously for 1 minute (`for: 1m`), at Prometheus' 15 s evaluation. 0.2 is from the roadmap; the 5-call floor and the 1 minute are untuned defaults.
- **Empty is not 0:** each term of the numerator is `or vector(0)`, so a role with no series (no fallback model configured) does not make the whole share empty.
- **Known limits:** a process restart drops its counters to 0, which `increase()` reads as a reset, not as calls. A process that has not been scraped since its last calls (the 15 s scrape interval) loses those calls. The share mixes the API's and the worker's calls, so a batch job can fire it alone.

## Benchmark (stage 4)
Added 2026-12-13 (S4-20). Code: `evals/bench.py`; command: `make bench` (scripts/bench.py); runs: `evals/results/bench/<UTC time>.json`; tables: REPORT.md "Benchmark" and "Cost per 1000 requests".
- **Questions:** the IDs in `evals/bench_queries.toml`, all 24 of the stage 2 test set (user's choice). They are read from `evals/test_set.toml`, nothing is scored, and nothing is tuned on them.
- **Phases:**
  - cold: the first question once, as the API process's first model call. Checked with `/metrics` before the run: every `fd_model_calls_total` series must be 0. A warm API stops the run, unless `WARM_OK=1`, which leaves the cold request out;
  - sequential: every question, `[bench] runs` (3) times, one request at a time;
  - concurrent: the first `[bench] concurrency` (20) questions sent at once.
- **Cache:** each request is a new session, so the answer cache is skipped (`X-Cache: bypass`; user's choice). With no stored memory, the first turn of a session sends the same messages as a stateless request.
- **Client times** (the `/v1/ask/stream` route, timed by the benchmark client):
  - end to end (e2e): from sending the request to the `done` or `error` event;
  - TTFT: to the first `token` event, the first text the user sees. A request that streamed no text has no TTFT, and the tables give how many did. The model may write a short line before its tool calls, so this can come long before the answer;
  - answer token (from the trace): the start of the request's last `model.call` span plus its `ttft_s`, counted from the request's start on the server. It includes every tool call before the answer. None when the last call streamed no token;
  - model-call TTFT: the `ttft_s` of each `model.call` span, measured by the service's model client (S4-03).
- **Percentiles:** nearest rank (as in stage 1), over the answered requests of a phase. With fewer than 100 requests, p99 is the slowest one.
- **Stages:** from each request's trace (`GET /v1/traces/{id}`). A span's self-time is its duration minus its children's. Self-times are summed per stage group (`STAGE_GROUPS`), and the trace's unaccounted time is a group of its own. Tools run one after another, so a request's groups add up to its end-to-end time. The report says for how many traces this holds within 1 % (at least 5 ms). A span name with no group is counted as "other spans" and named, and a test checks that every span the code opens has a group.
- **Cost per 1000 requests:** 1000 x the mean `cost_usd` of the answered cold and sequential requests, as the service reported it (OpenRouter's cost, the fallback's calls included). Cross-check: the tokens of the `model.call` spans x the price OpenRouter's `GET /api/v1/models` lists on the run's day, saved in the run. The concurrent phase is left out, because its requests may stop on limits; the whole run's spend is given apart.
- **Local parts:** the query embedding and the reranker run in the API process, so they cost $0 per call. Their time (`search.embed`, `search.rerank` totals) is given per 1000 requests, with the CPUs Docker gives the containers. No CPU price is assumed (user's choice). The LLM judge is not in the request path ($0 per request).
- **Failures:** a request that ended without `done` (an HTTP error, an `error` event, a client timeout or a network error) is recorded with its status and code. It is counted in the tables and left out of the latency and cost figures.
- **Known limits:** one machine and one run of each question per pass. Docker Desktop's VM shares the Mac's CPU with the client and the other containers. Provider latency changes during the day. A cold start also depends on what the OS still has cached.

## Optimization (stage 4)
Added 2026-12-13 (S4-21), before the after-run. Code: `evals/optimization.py`; command: `make optimization-report` (free, no model call); the compared runs: `evals/optimization.toml`; table: REPORT.md "Optimization: before and after".
- **Step (user's choice):** rerank 15 candidates instead of 30 (`[reranking] candidates`). The count comes from the latency target and is not tuned on any eval set: a -30 % cut needs the rerank time at or below about 60 % of the before run's, so at most about 18 candidates, and 15 leaves a margin.
- **Before:** bench run `20261213T152341Z` (S4-20), the stage 2 run and `retrieval.json` committed at 9ecd1b0, and the stage 3 run `20261130T104629Z`.
- **Headline:** the change of the sequential end-to-end **mean**, because the stage means add up to it, so a gain can be traced to a stage. p50, p95 and p99 are shown next to it. The target is -30 % or better.
- **Acceptance:** the step counts only when `make eval-gate` and `make agent-gate` pass on the after runs at the unchanged `[eval_gate]` and `[agent_gate]` thresholds. Each check is shown before and after.
- **No retuning:** if the gain is under 30 % or a gate fails, the report says so, and no setting is changed to pass.
- **Estimates in the plan** are arithmetic on the before run, and the report marks them as estimates:
  - fewer candidates: the rerank stage mean x (1 - new / old candidates), assuming the time is linear in the candidates;
  - a long-lived MCP server: the MCP start and stop stage mean;
  - prompt caching: the model cost with the fixed prefix (the first call's prompt) read from the cache at 0.1x the input price on every call, an assumption of Anthropic's usual ratio that was not checked live.
- **Known limits:** the before and after runs are on different hours, so the model's latency varies on its own; the table shows the model stage next to the rerank stage so that this can be seen.

## Benefit (stage 5)
Added 2026-12-14 (S5-02). Code: `factory_docs.benefit` (the set and the manual file) and `evals/benefit.py` (the run, the scoring and the report); commands: `make benefit-check`, `make benefit-sheet`, `make benefit-run` (paid) and `make benefit` (free); section: REPORT.md "Benefit: the assistant against a person".
- **Questions:** the 10 answerable questions of `evals/benefit_set.toml`, in the test-set format. Claude drafted them and their labels at the user's request. None repeats a question or an evidence quote of the other eval sets (`make benefit-check`).
- **The person:** answers every question by hand from `data/raw/`, with only the questions in view (`make benefit-sheet`), and records the minutes, the value, the document and the page in `evals/manual_baseline.toml`. The cap is 10 minutes (`[benefit] max_seconds`); after it, the question is not found.
- **The service:** every question `[benefit] runs` times (3), one request at a time over `/v1/ask/stream`, each in a new session so the answer cache is skipped. The run keeps the answer text.
- **Correct with a source** (the same rule for both sides): every key fact is in the answer (`fact_in`: one accepted spelling, ignoring case and runs of whitespace), and the source is an evidence document of the question.
  - The person's source is the document they wrote down.
  - The service's source is a document its answer cites inline (a chunk `[D033-s-0012 "..."]` or a registry record `[D038]`). Its citation check must have passed (`ok` or `repaired`), and it must have answered (stop reason `answered`). A failed citation check counts as no source, even when the value is right.
- **Time:** the person's minutes against the service's end-to-end seconds on the client. Medians by nearest rank (as in stage 1): over the 10 questions for the person, over the answered requests for the service.
- **Cost per answer:** the mean over the 10 questions of the person's time x the cited labour cost (`[benefit] labour_cost_eur_per_hour`, EUR, converted with `usd_per_eur`, both with their source and date). The service's is the mean `cost_usd` it reported: the model calls only, because the embedding and the reranker run locally.
- **Ratios:** the person's median time over the service's, and the person's mean cost over the service's. Nothing is extrapolated to a year, a plant or more people.
- **Label changes after the fact** are allowed only for spelling and punctuation of a right value, apply to both sides, and are written in the label file with their date.
- **Known limits:** one person (the author), who knows the corpus; times in whole minutes; 10 questions; the questions were drafted by Claude, which built the system; the labour cost is the EU whole-economy average, not an EHS specialist's wage.

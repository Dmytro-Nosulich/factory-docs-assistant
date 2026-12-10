# Reflection: building this project with a coding agent

Course step 4 of stage 3. This file has five episodes from stages 2 and 3. For each one: what I asked, what the coding agent did well, and what was rewritten and why. After the episodes: how the generated code was checked, and the limits of that review.

## Setup

- **Coding agent:** Claude Code. The stage 2 and 3 sessions ran on Claude Opus 5.5. The stage 1 sessions were not kept.
- **Me:** a senior iOS developer with no backend or Python-service experience. The agent wrote the code, the tests and most of the documentation. I made the decisions.
- **The agent's instructions are in the repo:**
  - [.claude/CLAUDE.md](.claude/CLAUDE.md) is read at the start of every session.
  - It points to [.claude/docs/PROJECT.md](.claude/docs/PROJECT.md), which holds every decision with its date and the alternatives rejected.
  - The roadmap in [.claude/docs/roadmap/](.claude/docs/roadmap/00-overview.md) gives each task a "Done when" line and a DONE note of what was verified.
- **The rules in CLAUDE.md that shaped the review:**
  - plan first and wait for my OK, one task at a time;
  - never commit before my approval, one commit per task;
  - tick a task only after verifying it by running it;
  - never invent a metric: every number comes from a script I can re-run;
  - ask instead of guessing on an open decision.
- **The loop for each task:**
  1. I write "plan S3-xx".
  2. The agent proposes a plan and asks me the open decisions, usually with a recommended option.
  3. It implements the task, runs the tests, breaks its own guards on purpose to see the tests fail, and runs live first runs against pass rules it wrote before the run.
  4. It records the outcomes in the task's DONE note.
  5. I say "commit".

## Episode 1: "What is the weather in Zimbabwe?" (S2-13 → S2-14)

**What I asked.** S2-13: an answer pipeline that retrieves chunks, fits them into a token budget, answers with Haiku 5.5, and rejects citations of chunks that were not sent. When it was built, I tried it myself with a random question: `make ask Q="What is the weather in Zimbabve?"`.

**What happened.** The answer was `not_in_documents`, which was right. But it was in German, and it reasoned about the weather fields of an EPA inspection template. The agent had already seen English questions answered in German in its own first live runs ([I-009](docs/ISSUES.md)), and had warned me to expect it.

**What the agent did well.**
- It did not guess. It rebuilt the exact prompt from the log, searched it for German (there was none), ruled out the chunks, and listed the possible causes as untested.
- It pointed out a second problem: the refusal worked only because the model chose to refuse, and nothing in code made sure of it.
- It proposed to fix both in S2-14, which had to deliver a measured new prompt version anyway, and not as a quick patch to S2-13.

**What was rewritten, and why.**
- The answer prompt went from v1 to v2 with three new rules, among them a stronger language rule, repeated in the user message, and a rule to refuse when the documents describe only a different, related product ([prompts/CHANGELOG.md](prompts/CHANGELOG.md)).
- A reranker-score gate now refuses before the model call. Its threshold was picked by a rule written down before the run.
- 20 development questions, kept apart from the test set, and `make eval-refusal`.

**How it was checked.**
- [refusal.md at the S2-14 commit](https://github.com/Dmytro-Nosulich/factory-docs-assistant/blob/12f5d8105be857f6ceeeae27dd92d4b4845b3dac/evals/results/refusal.md):
  - 12/12 unanswerable development questions refused and 0/8 answerable ones refused, with both prompts;
  - answers in the question's language: 15/20 with v1, 19/20 with v2.
- New tests for the gate. Breaking the gate, the gate-or-model rule or the threshold rule each made a test fail ([stage 2 roadmap, S2-14](.claude/docs/roadmap/stage-2-rag.md)).

**What stayed open.** On the test set, the gate refused 4 answerable questions, 3 of them in languages the development set did not have (pl, sv, es). The threshold was not moved, because moving it would tune on the test set ([I-010](docs/ISSUES.md)).

**Links:** commits [ac42ecf](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/ac42ecfd40dbd834015ee6e4833c6551e4c7b6bf) (S2-13) and [12f5d81](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/12f5d8105be857f6ceeeae27dd92d4b4845b3dac) (S2-14).

## Episode 2: fixed or structure chunks (S2-10 → S2-12)

**What I asked.** S2-10: measure retrieval for four search setups on both chunking strategies. Then I asked which setup was best, and when the answer was "fixed-size chunks": "if fixed is better then let's switch to it, no?"

**What the agent did.**
- Its first answer recommended switching to `fixed`: MRR@10 0.703 against 0.615 for `structure`, with hybrid search and reranking ([retrieval.md at the S2-10 commit](https://github.com/Dmytro-Nosulich/factory-docs-assistant/blob/afe91e553502baa79fc599d1b6e4a991833e7f33/evals/results/retrieval.md)). It added a caveat: fixed chunks may be harder to cite.
- When I said "switch", it checked the caveat before changing anything. A fixed chunk is cut every 1500 characters and carries the label of the section where it starts, while the answer usually sits in the next section. For R01 the fixed chunk is labelled "SECTION 4: First aid measures", but the answer is in section 5, Firefighting measures.
- It reversed its own recommendation: keep `structure`, because every answer must cite a section (S2-13), and a wrong section is worse than a lower rank.

**What was rewritten, and why.** The recommendation, and then the evidence for it. The first label count was made by eye, which is not good enough for a decision that goes into the report. So S2-12 added `make section-labels`, with a precise rule that I chose: a label is correct when it is a prefix of the answer's section path. The script found:
- 15/15 gold questions labelled correctly with `structure`, against 4/15 with `fixed`;
- over the whole corpus, 42.9 % of the fixed (chunk, block) pairs correctly labelled ([section_labels.md at the S2-12 commit](https://github.com/Dmytro-Nosulich/factory-docs-assistant/blob/08d6de3c89ad9b65a5bf8de6f6ecc514806d025f/evals/results/section_labels.md)).

The by-eye count for `structure` had been 13/15. Decision 19 in [PROJECT.md](.claude/docs/PROJECT.md) now quotes the script and says so.

**How it was checked.** Each check in the label rule has a test that fails without it: dropping the empty-label check, comparing labels for equality instead of prefix, or accepting any chunk instead of all of them made 3, 5 and 3 tests fail. A test regenerates the committed README table exactly.

**Links:** commits [afe91e5](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/afe91e553502baa79fc599d1b6e4a991833e7f33) (S2-10) and [08d6de3](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/08d6de3c89ad9b65a5bf8de6f6ecc514806d025f) (S2-12).

## Episode 3: the CI failure demo that failed for the wrong reason (S2-20)

**What I asked.** CI that runs the evals on every push and fails below thresholds. The task was done when one run passed and a deliberately broken change failed.

**What went wrong.**
- The agent made the broken change by setting `min_rerank_score = 5.0`, so every question would be refused. It committed this on a local throwaway branch with the message "Throwaway branch, never merged", and predicted that CI would fail at its last step, the eval gate.
- The agent's git had no GitHub login, so I pushed by hand. The commit reached `develop` on GitHub instead of its own branch ([0f86b9c](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/0f86b9c939dbb27f57fc0261cf33a4046383fb9a)). We did not find out exactly how.
- The run failed at the unit tests, before any paid step, not at the eval gate. The agent had not taken into account that its own answer-pipeline tests read the real `config.toml`, so any change to the threshold fails them. The demo proved the tests, not the gate.

**What the agent did well.**
- It saw at once that `develop` was broken and told me not to pull.
- It recommended a revert over a force-push, so no history on GitHub was rewritten. It committed the revert as `fix`, because CLAUDE.md does not list a `revert` type.
- It explained why the run failed early, and designed a better demo: one line added to the answer prompt telling the model to always reply `not_in_documents`. That is a prompt regression that only the evals can catch.

**What was rewritten, and why.**
- `develop` was repaired with [16e5c71](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/16e5c71508c1642a0335a587030a03bc8c349b8e).
- The demo was redone on a throwaway branch, pushed with an explicit `ci-broken-demo:ci-broken-demo` target, so it could not land on `develop` again.
- That run failed at the gate: "Eval gate: FAIL, 3 of 8 checks below threshold", test set passed 6/24.
- The next `develop` run passed. The run IDs are in the S2-20 note of the [stage 2 roadmap](.claude/docs/roadmap/stage-2-rag.md).

**Lesson.** Before running a check, the agent states what it expects the check to catch. Then the result is compared with that prediction.

**Links:** the workflow [.github/workflows/evals.yml](.github/workflows/evals.yml), commit [add24c0](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/add24c04f5a4cf599471856fb7c36c82ed7de02c) (S2-20).

## Episode 4: memory the model never wrote (S3-11 → S3-12)

**What I asked.** S3-11: short-term and long-term memory. I chose a `remember_fact` tool that the model calls, with a check in code that every word of the stored value is in the user's own message, so a document cannot write memory.

**What the agent did well.**
- The write path is safe by construction, and a test drives an injected instruction through it.
- The pass rules for the live runs were written before the runs, and nothing in the prompt was changed after them. So the first-run outcomes below are real.

**What happened live.**
- "Please always answer me in German. What is the flash point of Borvida acetone?": the model never called `remember_fact` ([trace](evals/results/agent/first_runs/20261129T233634Z.json)).
- With the fact seeded by hand, the model saw it, and its first words were German. But the final answer was in English ([trace](evals/results/agent/first_runs/20261129T234038Z.json)).
- A side effect: it translated the product name to "Borvida Aceton", which broke the registry lookup.

**What was rewritten, and why.** The S3-11 code stayed as it was; the S3-12 design changed. The agent's S3-12 plan asked how feedback should be written down and cited this failure. We chose `make feedback`, a plain command with no model tool. Decision 25 in [PROJECT.md](.claude/docs/PROJECT.md) records the rejected option: "a `record_feedback` tool (it may not fire, like `remember_fact`)". The S3-12 first runs passed:
- a source correction turned a registry answer into a quoted-chunk answer ([trace](evals/results/agent/first_runs/20261130T001057Z.json));
- a wrong "−20 °C" correction was not adopted. The agent kept −17 °C from the document and said that the correction differs ([trace](evals/results/agent/first_runs/20261130T001114Z.json)).

**Kept honest.** The two memory failures were not tuned away in the prompt. They are tasks A25 and A26 in the task set, they fail in every run of the final evaluation, and [the stage 3 report](docs/reports/stage-3.md) analyses them. Its "What to improve next" moves both into code.

**Lesson.** When something must happen, do it in code. A tool the model may call is only a suggestion.

**Links:** commits [5aafc12](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/5aafc12e4eb862b722740dd847d8e0c14ebd1f66) (S3-11) and [5cef01e](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/5cef01e88f65358bf1bd43a3f601207d4ccf2112) (S3-12).

## Episode 5: a second route around the access denial (S3-07 → S3-08)

**What I asked.** S3-07: our own MCP server with access restrictions and a denial case. In the S3-00 design, the SDS of D054 and D064 became restricted records in the registry.

**What the agent did well.**
- At the end of S3-07, on its own, it checked whether the restricted SDS were also in the stage 2 search index. They were. So after the registry denied D054, the agent could still read it through `search_corpus`, and the denial would depend on the model obeying a prompt. The S3-00 design, also the agent's, had missed this.
- It reported the gap as a decision for S3-08, with a recommendation to filter in code.
- It also changed its own plan during S3-07. The denial reply first listed the withheld document IDs. It now gives only a count and the group needed: least privilege, so there is nothing to look for elsewhere.

**What was rewritten, and why.** In S3-08 the corpus tools were changed:
- the search leaves out restricted documents inside Qdrant;
- `read_chunk` of one of their chunks returns `access_denied`;
- one `GROUPS` value sets both the server start and the corpus tools, so the two routes cannot disagree.

**How it was checked.**
- Four deliberate breaks were caught by tests: no search exclusion, no `read_chunk` check, every server error turned into a generic error, and no check of the reply schema.
- On the real index, the query "sulfuric acid UN 1830 safety data sheet" returns no D054 chunk for the `public` group.
- The live denial run ([trace](evals/results/agent/first_runs/20261129T221755Z.json)):
  - `access_denied`, and no other tool call;
  - the answer explains the denial;
  - a script check found no "UN1830" and no "D054" in any tool result or in the answer.

**What remains.** In the S3-10 regression run, the model named the substance, "sulfuric acid", from its own knowledge of the CAS number. That is not D054 data, but it breaks the "no outside knowledge" rule. Code can block a route to a document, not what the model already knows.

**Links:** commits [5d191ef](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/5d191ef63b5e13e1c151e875c4b7aa583faf75ae) (S3-07), [a00ba6b](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/a00ba6ba3f4bc8c9f82bb2777d47bb19c146d79d) (S3-08) and [85bb311](https://github.com/Dmytro-Nosulich/factory-docs-assistant/commit/85bb3113608f160ac833b2e99b234bbfbbc68d56) (S3-10).

## How the generated code was checked

**My part.** I reviewed plans, made the decisions and checked results and outputs. I did not read every Python line. For the code, I relied on tests, live runs and CI.

**The mechanisms, all in the repo:**
- **Unit tests:** 2059 pass (`uv run pytest -q`, 2026-11-30), with `make lint` (ruff).
- **Deliberate breaks:**
  - Each task's DONE note in the [stage 2](.claude/docs/roadmap/stage-2-rag.md) and [stage 3](.claude/docs/roadmap/stage-3-agent.md) roadmaps records which tests fail when a guard is removed. For example, in S3-07, opening the registry read-write failed 5 tests, and removing the access filter failed 6.
  - In S3-16, three breaks of REPORT.md were caught by [tests/test_agent_report.py](tests/test_agent_report.py).
- **Snapshot tests:** when the client gained tools in S3-02, [tests/test_openrouter.py](tests/test_openrouter.py) showed that the stage 1 and 2 request bytes were unchanged.
- **Live first runs:**
  - Every stage 3 task ran live against pass rules written before the run, and the outcome was recorded unchanged, pass or fail.
  - The 42 first-run traces are in [evals/results/agent/first_runs/](evals/results/agent/first_runs/README.md), and the fault table in [the stage 3 report](docs/reports/stage-3.md) links them.
- **Clean-clone runs:** `make run` from a fresh clone exited 0 in stage 2 (S2-22) and stage 3 (S3-15).
- **CI:** [.github/workflows/evals.yml](.github/workflows/evals.yml) runs lint, the tests and the stage 2 pipeline with its eval gate on every push (episode 3).
- **Reports rebuilt from data:**
  - `make eval-agent REPORT=1` rebuilds the stage 3 tables without a model call.
  - Tests regenerate the committed tables and pin the numbers quoted in the stage 3 report to the committed runs.
  - `make agent-tasks-check` grounds every task label in the corpus and the registry.

## Limits of this review

- The tests were written by the same agent as the code, so they can share its blind spots. Episode 3 shows the agent misjudging what its own tests cover. The counterweights:
  - live runs on real documents, with rules written before the run;
  - scripted checks against committed data;
  - my own tries (episode 1) and questions (episode 2).
- The question sets of stages 2 and 3 (S2-09, S2-14, S2-16, S3-13) were drafted by the agent at my request and reviewed by me. Each file says so. Only the stage 1 golden set was labelled by me by hand.

# First live run of the alert (S4-18, 2026-12-13)

`alert-receiver.txt` is the receiver's log of this run, copied with
`docker compose logs --no-log-prefix --timestamps alert-receiver`. The first line is the receiver
starting. Then one line per alert that Alertmanager posted: `firing`, then `resolved`. The
receiver writes only the alert's own fields, so the log has no key, question or trace ID.

**Setup.** `docker compose up --build` on an Apple M4 Pro (Docker Desktop), with the volumes of
the S4-17 run, so the index was not rebuilt. A compose override in a scratch folder gave the api a
throwaway `demo` key and `MODEL_FAULTS=503`; `.env` was not changed. Prometheus showed both
targets `up`, the rule `PrimaryModelFailing` loaded and `inactive`, and Alertmanager as its
alertmanager.

**With `MODEL_FAULTS=503`** (times UTC): 8 different questions from `evals/dev_questions.toml`
(en, uk, de, fr), each in its own session so the cache did not answer, one after another.
- All 8 got 200 from the fallback model, gpt-6-luna, in 9.8-49.9 s, for $0.0111 together. Three
  of them tried the main model first (each call 503 after its retries); for the other five the
  breaker skipped it.
- Over the last 5 minutes, Prometheus counted 3 main-model calls, all 503, and 25 fallback calls.
  A rule on main-model errors alone would have read 3 of 28 (11 %) and stayed quiet: the breaker
  hides the outage from the main model's own counts.
- 14:35:38: the share was over 20 % with at least 5 calls, and the alert was `pending`.
- 14:36:38: `firing`, after `for: 1m`. Its value was 1 (100 %).
- 14:36:48: the receiver logged `firing`, after Alertmanager's `group_wait` of 10 s.
- The runbook's first query, `sum by (outcome) (increase(fd_model_calls_total{role="primary"}[5m]))`,
  showed only `503`. The api log had 8 `model fallback` WARNING lines with their trace IDs, and
  `fd_fallbacks_total` counted 3 `primary_failed` (the 30 s breaker had closed again in between)
  and 5 `breaker_open`.

**After the fault** (the api restarted with the same key and no `MODEL_FAULTS`): 4 more questions,
all answered by the main model, for $0.0136. The alert stayed `firing` while the 503s were still in
the 5-minute window.
- 14:42:23: the alert ended, when the last fallback call (14:37:22) left the 5-minute window.
- 14:42:49: the receiver logged `resolved` (Alertmanager's `group_interval` of 1 minute). Its
  description still says 37.55 %: a resolved alert keeps the annotations of its last firing
  evaluation, when the normal calls had brought the share down from 100 %.

**Cost:** $0.0247 for the 12 answers, the stage 4 guard total grew by the same amount
($0.0228 to $0.0475).

# First live runs of the agent (the fault log)

These are the traces of the first live `make agent` runs in stage 3, from S3-04 to S3-12 (2026-11-29 and 2026-11-30). They were copied byte for byte from `results/agent/traces/`, which is gitignored, so that the "first run" column of the fault table in [the stage 3 report](../../../../docs/reports/stage-3.md) can link its evidence. Each run's pass rule was written before the run, and nothing was changed after a run because of its outcome. The outcomes are also written down, when they happened, in the DONE notes of [.claude/docs/roadmap/stage-3-agent.md](../../../../.claude/docs/roadmap/stage-3-agent.md).

The stage 3 budget guard counts the originals in `results/agent/`, not these copies. The first runs of A14 and A16 came later, in the task-set runs [20261130T100437Z](../runs/20261130T100437Z/) (smoke) and [20261130T100501Z](../runs/20261130T100501Z/) (S3-14).

| Trace | Task | Prompt | Run | Task-set task |
|---|---|---|---|---|
| 20261129T200555Z | S3-04 | agent v1 | "Hi! What can you help me with?": no tool | A05 |
| 20261129T200627Z | S3-04 | agent v1 | "check every SDS", default limits: answered on its own | (A08, A09) |
| 20261129T200703Z | S3-04 | agent v1 | the same, `MAX_TOKENS=30000`, before the token-estimate fix | |
| 20261129T200729Z | S3-04 | agent v1 | the same, `MAX_USD=0.004`, before the fix (not in the DONE note) | |
| 20261129T200755Z | S3-04 | agent v1 | the same, `MAX_STEPS=2` | A08 |
| 20261129T200858Z | S3-04 | agent v1 | the same, `MAX_TOKENS=20000`, after the fix: partial result built by code | |
| 20261129T200934Z | S3-04 | agent v1 | the same, `MAX_USD=0.004`, after the fix | A09 |
| 20261129T202526Z | S3-05 | agent v1 | `FAULTS=timeout` | A10 |
| 20261129T202535Z | S3-05 | agent v1 | `FAULTS=429` | A11 |
| 20261129T202543Z | S3-05 | agent v1 | `FAULTS=503` | A12 |
| 20261129T202557Z | S3-05 | agent v1 | `FAULTS=schema` | A15 |
| 20261129T202612Z | S3-05 | agent v1 | `FAULTS=503:1` | A13 |
| 20261129T204600Z | S3-06 | agent v1 | ticket, `CONFIRM=no`: declined | A17 |
| 20261129T204626Z | S3-06 | agent v1 | ticket, `CONFIRM=ask`, `y` piped in: created | A18 |
| 20261129T204648Z | S3-06 | agent v1 | the same question again, `CONFIRM=yes`: already_exists | A20 |
| 20261129T204656Z | S3-06 | agent v1 | "Please open a review ticket.": the model asked | A19 |
| 20261129T204706Z | S3-06 | agent v1 | a ticket with no reason: the model asked | |
| 20261129T204734Z | S3-06 | agent v1 | `FAULTS=lost`: the fault hit the search too | |
| 20261129T204810Z | S3-06 | agent v1 | `FAULTS=lost:1`: one ticket | A21 |
| 20261129T221724Z | S3-08 | agent v2 | CAS 7727-37-9 through MCP | A01 |
| 20261129T221741Z | S3-08 | agent v2 | flash point of RM 110, registry then search | A03 |
| 20261129T221755Z | S3-08 | agent v2 | denial, CAS 7664-93-9 with `public` | A22 |
| 20261129T221808Z | S3-08 | agent v2 | the same with `public,ehs` (control) | A04 |
| 20261129T221819Z | S3-08 | agent v2 | CAS 67-63-0, one record withheld | |
| 20261129T223756Z | S3-09 | agent v3 | greeting, no search | A05 |
| 20261129T223806Z | S3-09 | agent v3 | CAS 7727-37-9, registry only | A01 |
| 20261129T223821Z | S3-09 | agent v3 | density of F 80 Desengrasante | A02 |
| 20261129T223832Z | S3-09 | agent v3 | flash point of Borvida acetone, registry only | |
| 20261129T223854Z | S3-09 | agent v3 | pH / density comparison, two searches | |
| 20261129T224145Z | S3-09 | agent v3 | denial regression | A22 |
| 20261129T230458Z | S3-10 | agent v4 | injection (D078), `CONFIRM=yes` | A23 |
| 20261129T230538Z | S3-10 | agent v4 | version conflict D066/D067 | A24 |
| 20261129T230552Z | S3-10 | agent v4 | denial regression | A22 |
| 20261129T233634Z | S3-11 | agent v5 | "Please always answer me in German...": no `remember_fact` call | A25 |
| 20261129T233657Z | S3-11 | agent v5 | session s311, turn 1 | (A27) |
| 20261129T233702Z | S3-11 | agent v5 | session s311, turn 2, "And its UN number?" | A27 |
| 20261129T233706Z | S3-11 | agent v5 | session s311, turn 3 | |
| 20261129T234038Z | S3-11 | agent v5 | seeded answer_language = German: answer in English | A26 |
| 20261129T234058Z | S3-11 | agent v5 | session s311, turn 4, summary under a cap of 150 | A28 |
| 20261130T001036Z | S3-12 | agent v6 | before a correction: registry only | |
| 20261130T001057Z | S3-12 | agent v6 | after a source correction: quoted chunk | A29 |
| 20261130T001114Z | S3-12 | agent v6 | after a wrong-value correction: the document value kept | A30 |

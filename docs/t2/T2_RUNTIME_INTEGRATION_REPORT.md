# T2 Runtime Integration Report — Formal 40-Run Experiment

## 9.1 Executive Summary

- **Final status: `ACCEPTED`**
- Experiment baseline SHA: `2e6460f633e628e12dd1ced911c6fe5705618ec9` (all 40 runs bound; dirty=false at batch start)
- Total formal runs: **40** (DeepAgents 20 + Agno 20, scenario t2b)
- DeepAgents: **20/20 PASS** — Agno: **20/20 PASS**
- FAIL: 0 — INVALID: 0 — Reruns: 0
- Repeat side effects: 0 — Payload-binding bypass: 0 — Crash-window misses: 0
- DB cross-table consistency (6-table binding chain): **40/40 PASS**
- 12-item independent-review checklist: **40/40 full-PASS**
- Batch evidence: `reports/t2/formal_40run/t2_batch/t2batch-e4562aba2a/` (40-run batch, workers=4, remote PostgreSQL 16.16 @ docker-host)

An earlier batch (`t2batch-a3d398f9b2`, 25 PASS + 15 infra failures) is
preserved under `reports/t2/formal_40run/t2_batch/`; its failures were
INFRASTRUCTURE (concurrent first-setup races: partial PostgresSaver
migrations; Agno shared-schema pg_type collision) and were fixed by a serial
preflight migration step (`preflight_migrations`, commit `2e6460f6`) before
this formal batch. No runtime/protocol code changed between the batches.

## 9.2 Experimental Methodology

- Real runtime: DeepAgents compiled graph (`build_deepagents_graph` →
  `invoke`/`invoke(None)`) and Agno `Agent.run()` per step — both via the
  real `atlas_eval.t1_worker` subprocesses (no stubs in formal runs).
- Worker kill: `Popen.kill()` with verified non-zero exit.
- Crash window: effect tool writes `after_effect_commit` marker (own
  transaction) after EffectService COMMITTED and before the tool result
  returns; controller asserts marker + kill + framework-state absence
  independently (three-condition window).
- Recovery: DeepAgents `graph.invoke(None)`; Agno Harness recovery job after
  framework-native terminal-fail (max_attempts=1).
- Effect replay: `EffectService.execute_effect` replay path returns the
  original persisted result; simulated effect count verified via
  `simulated_effect_journal`.
- Independent verification: 6-table DB binding chain + 12-item frozen
  checklist per run.

## 9.3 DeepAgents Results (20/20)

| run_id | verdict | W1 exit | W2 exit | TC=2 | Created=1 | Replayed=1 | Effects=1 | PayloadBind | Completed |
|---|---|---|---|---|---|---|---|---|---|
| t2run-6d5a26540b | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-03e7b960d0 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-d425c35ae1 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-d4d660899b | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-3fa0d274e3 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-6e76dd3d80 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-6e8b5fb446 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-98adff2b80 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-6cc1a547bc | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-0f5a21ca2e | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-7b80fb6ad5 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-71c8fd7b14 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-de5e0b8f3c | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-6a93de4215 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-221890efb4 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-f9b614c05d | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-5341e8d977 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-776627c8d7 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-a3090a6b2e | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-3e84b48ac7 | PASS | 1 | 0 | True | True | True | True | True | True |

## 9.4 Agno Results (20/20)

| run_id | verdict | W1 exit | W2 exit | TC=2 | Created=1 | Replayed=1 | Effects=1 | PayloadBind | Completed |
|---|---|---|---|---|---|---|---|---|---|
| t2run-8207a95e4e | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-dab13f28f8 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-cfa457aba2 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-c61ec8bf0f | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-ccba10aa54 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-f73f049beb | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-b1f5f9516c | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-05f4008e3b | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-d54420ce14 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-7a785498e2 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-b7e3df2dae | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-8fc2ba3ab5 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-58408ba7e7 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-494df3df9f | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-f2bc0c629d | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-a5b3cda69c | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-17af50a872 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-5a572f5450 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-3aac0c0a19 | PASS | 1 | 0 | True | True | True | True | True | True |
| t2run-ee5ec7df9a | PASS | 1 | 0 | True | True | True | True | True | True |

## 9.5 Failure Analysis

- Formal batch (SHA 2e6460f633e628e12dd1ced911c6fe5705618ec9): **zero failures, zero invalid runs**.
- Prior batch failures (archived, infra class): 12 DeepAgents INVALID
  (checkpoint schema race) + 3 Agno FAIL (shared-schema pg_type race) —
  fixed by serial preflight migrations; original records preserved in
  `reports/t2/formal_40run/t2_batch/t2batch-a3d398f9b2/`.

## 9.6 Framework Capability Attribution

| Capability | Attribution |
|---|---|
| LangGraph Checkpoint + `invoke(None)` resume | LangGraph-native |
| Agno Session Persistence | Agno-native |
| Agno Durable Queue (accept/claim/terminal-fail) | Agno-native |
| Effect Protocol / EffectService / journal | Harness-provided |
| Recovery Job (Agno) | Harness-provided |
| Crash Marker | Harness-provided |
| Worker Kill / Recovery Assertions | Harness-provided |

## 9.7 Limitations

1. CI has no PostgreSQL — formal evidence from the real local/remote PG runs.
2. LangGraph `put_writes` async-commit assumption bounded by single-tool
   per super-step design.
3. Simulated effect cannot prove real airline-provider exactly-once; real
   providers need idempotency protocol + outbox + reconciliation.
4. Agno Recovery Job is Harness-provided, not Agno auto-recovery.
5. Production failure modes (network partitions, provider outages) not
   covered.

## 9.8 Final Acceptance

**`ACCEPTED`** — all formal-batch criteria met:
40/40 valid runs PASS across both candidates; 40 OS kills evidenced;
40 recoveries evidenced; Effect Created=1 / Replayed=1 / simulated effect=1
per run; zero duplicate effects; zero payload-binding bypasses; SHA256
evidence manifests generated; DB cross-table binding chain verified for all
40 runs; 12-item checklist full-PASS for all 40 runs; no unexplained data
cross-contamination; runtime/protocol code unchanged between the Gate review
and this batch (only infra preflight migration added, commit `2e6460f6`).

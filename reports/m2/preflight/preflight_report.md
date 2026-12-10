# M2 Preflight Report

Evidence dir: `reports\m2\preflight`

| Check | Status | Detail |
|---|---|---|
| pg_parent_connect | PASS | PostgreSQL 16.16, compiled by Visual C++ build 1944, 64-bit |
| pg_worker_connect | PASS | PostgreSQL 16.16, compiled by Visual C++ build 1944, 64-bit |
| langgraph_postgres_cross_process | PASS | checkpoint written by one process, read by another |
| agno_postgres_session_persistence | PASS | Agno session persisted by one process, read by another |
| agno_durable_queue_max_attempts_1 | PASS | worker loss -> terminal failed; no auto replay |
| effect_ledger_concurrent_idempotency | PASS | exactly one effect; concurrent loser replayed |
| effect_ledger_payload_conflict | PASS | same key, different payload -> rejected |
| t1_smoke_deepagents_langgraph | PASS | real kill + restart + recovery |
| t1_smoke_agno | PASS | real kill + restart + recovery |
| t2_window_deepagents_langgraph | PASS | after_effect_commit window: recovery reused committed effect, no duplicate |
| t2_window_agno | PASS | after_effect_commit window: recovery reused committed effect, no duplicate |

## Summary

- PASS: 11
- FAIL: 0
- ENV_BLOCKED: 0

## Verdict: **M2_PREFLIGHT_PASSED**

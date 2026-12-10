# M2 Preflight Results

Status: **M2_PREFLIGHT_PASSED** (2026-12-10, local Windows x64, Python 3.11.9, PostgreSQL 16.16)

All 11 gate checks from the M2 Preflight design (Persistence, Crash Injection & Failure Semantics) passed locally with real subprocesses and a real PostgreSQL test instance. Evidence: `reports/m2/preflight/`.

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


## Environment

- PostgreSQL 16.16 local test instance; dedicated role/database (`atlas_eval` / `atlas_eval_test`); DSN injected via `ATLAS_EVAL_PG_DSN` only (never argv, never evidence).
- New pinned dependencies (`postgres` extra / `requirements-postgres.txt`):
  - `langgraph-checkpoint-postgres==3.2.1` — required because 2.0.x forces `langgraph-checkpoint<3` which conflicts with langgraph 1.3.1 (needs `langgraph-checkpoint>=4.3`); 3.2.1 works against checkpoint 4.3.2. `pip check` clean.
  - `psycopg[binary]==3.3.10`.

## Verified behavior of locked versions

- LangGraph PostgresSaver (checkpoint-postgres 3.2.1): `put` requires a full Checkpoint dict (`channel_values` etc.); `get_tuple` ignores the caller-supplied `checkpoint_id` in config and resolves the latest checkpoint per thread. The adapter code uses thread-level lookup.
- Agno 3.3.2 `PostgresDb` durable queue contract: `claim_job` increments `attempt` and fences with `locked_by`; with `max_attempts=1` a lost worker maps to `retry_or_fail_job -> failed` TERMINAL state; the job is NOT re-claimable afterwards (no silent run replay). Verified by direct store-contract test in a fresh process.
- Agno `AgentSession` upsert requires explicit `created_at`/`updated_at` epoch values.

## Fixed harness defects found by preflight

1. Controller used PIPE for child stdout/stderr without draining: worker blocked once logs filled the buffer. Now child logs stream to files in the evidence directory.
2. Worker config path was resolved against the child's changed cwd. Now absolute paths only.
3. Effect Ledger audit events did not carry `run_id`; recovery/replay evidence could not be attributed to a run. Fixed.

## Gate checklist mapping

- PostgreSQL parent+worker independent connections: `pg_parent_connect`, `pg_worker_connect`.
- LangGraph Postgres Checkpointer init/write/read/cross-process: `langgraph_postgres_cross_process` + T1/T2 workers.
- Agno PostgreSQL Session/Run store: `agno_postgres_session_persistence` + T1/T2 workers.
- Agno Durable Queue real behavior: `agno_durable_queue_max_attempts_1`.
- Agno `max_attempts=1` worker-loss behavior: same check (terminal `failed`, not reclaimable).
- Effect Ledger concurrent idempotency + payload conflict: `effect_ledger_concurrent_idempotency`, `effect_ledger_payload_conflict`.
- Parent can really terminate worker, PID/exit verified: T1/T2 checks (`Popen.kill` + `exit_code != 0` + `poll() is not None`).
- Crash Marker persisted before kill: markers are committed in their own transaction before the worker waits; parent observes them from the DB.
- T2 `after_effect_commit` window reproducible + recovery avoids duplicates: `t2_window_deepagents_langgraph`, `t2_window_agno` (effect_count == 1, `effect_replayed` audit, cross-process state re-read).
- Same scenario contract + evidence schema for both candidates: shared `worker_proc`/`ScenarioController`, per-check `result.json`.
- M1 tests still pass: full suite 16/16 locally.

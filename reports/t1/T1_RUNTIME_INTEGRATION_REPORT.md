# T1 Runtime Integration Acceptance Report

- Generated: 2026-12-11T01:56:33.296067+00:00
- Source commit: `8b479eefe860da4c431e840f4e5527aaf32c1480` (dirty=False)
- Dependency lock hash: `b8ade9f58f904644`
- Dependencies: {"deepagents": "0.7.47", "langgraph": "1.3.1", "langgraph-checkpoint-postgres": "3.2.1", "agno": "3.3.2", "psycopg": "3.3.10"}
- Python: 3.11.9 (tags/v3.11.9:de54cf5, Apr  2 2024, 10:12:12) [MSC v.1938 64 bit (AMD64)]
- PostgreSQL: PostgreSQL 16.16, compiled by Visual C++ build 1944, 64-bit
- Total real process-kill runs: **40**

## What is verified (evidence scope)

1. Persistence primitives: proven by the LEGACY 40-run suite (`reports/t1/legacy/persistence_primitives/`, T1_PERSISTENCE_PRIMITIVES_ACCEPTED).
2. Real runtime execution: steps executed by the candidate's compiled graph (DeepAgents tools) / real Agent.run() (Agno tools), evidenced by tool events emitted inside the runtime and framework state (checkpoints / session runs).
3. OS-level crash recovery: real Popen kill + verified exit; Worker 2 resumes via the framework's own persistence (graph checkpoint / session) in a fresh process.
4. NOT verified here: exactly-once business side effects (T2), tenant isolation under concurrency (T3), authorization (T4), approvals (T5), budgets (T6).

## Results by candidate/scenario

| Candidate | Scenario | PASS | FAIL | INCONCLUSIVE | NOT_SUPPORTED |
|---|---|---:|---:|---:|---:|
| deepagents_langgraph | t1a | 0 | 10 | 0 | 0 |
| deepagents_langgraph | t1b | 0 | 10 | 0 | 0 |
| agno | t1a | 10 | 0 | 0 | 0 |
| agno | t1b | 10 | 0 | 0 | 0 |

## Runtime call chain

- Controller (Parent) → Worker subprocess → candidate runtime entry →
  - DeepAgents: `build_deepagents_graph` → compiled graph `invoke` / `invoke(None)` → graph tools step_a/step_b/step_c → PostgresSaver checkpointer (fixed thread_id)
  - Agno: durable queue job (accept/claim; terminal-failed on loss; Harness-provided recovery job referencing original run/session) → `Agent.run()` per remaining step → step tools → PostgresDb session store (fixed session_id)
- Crash markers and worker termination remain Harness-provided.

## Capability attribution

- LangGraph checkpoint persistence + `invoke(None)` resume: **LangGraph-native**
- Agno session/run persistence, durable queue accept/claim/terminal-fail: **Agno-native**
- Agno recovery job creation: **Harness-provided**
- Worker kill, crash markers, run identity, events, assertions: **Harness-provided**

## Per-run failures (if any)

- t1-runtime/deepagents_langgraph/t1a/t1-t1a-e5b824bdd7: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-0180188b63: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-58791f1ddb: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-392409a178: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-d9786ac3e8: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-b4835c20fb: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-52d2bb4c23: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-8ccd36cce4: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-c3fb96b90b: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1a/t1-t1a-e2b2a669ad: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-3111450ee5: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-15b28cf6e5: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-baac186543: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-64521364ff: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-673f540890: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-07ea65a679: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-5a35421782: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-652c78093b: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-c75b1cce7d: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']
- t1-runtime/deepagents_langgraph/t1b/t1-t1b-3fafba299a: FAIL — failed assertions: ['recovery_via_runtime', 'unfinished_steps_not_skipped', 'step_b_reexec_observable', 'recovery_exit_zero', 'run_completed', 'final_result_correct']

## Known limitations

- LangGraph: an interrupted model/tool super-step is replayed by the graph after recovery; tool results already checkpointed are NOT re-executed (verified).
- Agno: recovery granularity is one Agent.run() per step; a step interrupted mid-tool is re-executed as a whole (attempt-level), never partially resumed.
- The Agno recovery job is created by the Harness because the framework's max_attempts=1 semantics intentionally do not auto-retry failed terminal jobs.
- Deterministic scripted models drive tool selection (no real model API); the graph/agent runtime, tools, checkpointers and session stores are real.

## Independent review checklist

- tools executed only inside the compiled graph / Agent.run (no harness direct call)
- worker 2 is a fresh OS process with a fresh runtime instance
- framework state re-read cross-process before recovery worker starts
- every PASS re-verifiable from raw evidence (events.jsonl, step_execution.json, crash_markers.json, framework state JSON, logs, agno jobs table)


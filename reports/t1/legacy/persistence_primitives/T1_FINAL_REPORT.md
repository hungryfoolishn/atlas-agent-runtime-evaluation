# T1 — Worker Crash Recovery Final Evaluation Report

- Generated: 2026-12-10T09:44:16.398914+00:00
- Git commit: `8a2fafa0f3cecee66e9acf378bee09dbc3dbb0d1`
- Python: 3.11.9 (tags/v3.11.9:de54cf5, Apr  2 2024, 10:12:12) [MSC v.1938 64 bit (AMD64)]
- deepagents 0.7.47 / langgraph 1.3.1 / langgraph-checkpoint-postgres 3.2.1 / agno 3.3.2
- PostgreSQL: PostgreSQL 16.16, compiled by Visual C++ build 1944, 64-bit
- Total real process-kill runs: **40**

## Results by candidate/scenario

| Candidate | Scenario | PASS | FAIL | INCONCLUSIVE | NOT_SUPPORTED |
|---|---|---:|---:|---:|---:|
| deepagents_langgraph | t1a | 10 | 0 | 0 | 0 |
| deepagents_langgraph | t1b | 10 | 0 | 0 | 0 |
| agno | t1a | 10 | 0 | 0 | 0 |
| agno | t1b | 10 | 0 | 0 | 0 |

## Capability attribution

- Graph Checkpoint (per-step state, cross-process read): **LangGraph-native** (PostgresSaver)
- Agno Session/Run persistence + Durable Queue acceptance/claim: **Agno-native**
- Agno queue worker-loss terminal failure: **Agno-native** (framework sweep with max_attempts=1)
- Agno recovery job creation after failed terminal job: **Harness-provided** (references original run/session/job)
- Worker process kill + exit verification: **Harness-provided**
- Crash Marker persistence & observation: **Harness-provided**
- Run identity (run/tenant/thread/session/attempt): **Harness-provided**
- Step execution events & step_execution records: **Harness-provided**
- Final recovery correctness assertions: **Harness-provided**

## Per-run failures (if any)

- none — all runs PASS; every run has independent evidence under reports/t1/

## Known limitations

- T1 does not evaluate business-effect exactly-once (that is T2).
- Step B is re-executed from its start when interrupted mid-step; intra-step resumption of partial reads is NOT claimed and both candidates behave the same.
- For Agno, recovery after a terminal-failed job is provided by the Harness (new recovery job referencing original run/session/job); Agno-native recovery of a failed terminal job does not exist by design (max_attempts=1).
- LangGraph resumption reads the latest checkpoint per thread and skips already-persisted steps; node-level intra-step continuation is not claimed.

## Independent review checklist

- kill verified via Popen.wait() exit code != 0 and poll(); marker committed in its own DB transaction before the kill
- worker 2 is a fresh OS process with fresh framework connections; state re-read from PostgreSQL
- every PASS re-verifiable from raw evidence (events.jsonl, step_execution.json, crash_markers.json, framework states, logs)


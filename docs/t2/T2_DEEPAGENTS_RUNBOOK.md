# T2 DeepAgents Formal Experiment Runbook

This document describes how to execute a single T2 formal experiment for the
DeepAgents + LangGraph candidate, the 25 expected assertions, and
troubleshooting steps.

## Prerequisites (preflight)

Before starting any experiment, run the preflight script:

```bash
python -m atlas_eval.t2_preflight_deepagents --evidence-dir reports/t2/preflight_deepagents
```

All checks must report PASS. The preflight JSON is archived as evidence.

| Check | Requirement |
|---|---|
| git_state | Clean tree; SHA matches expected |
| dependency_versions | deepagents==0.7.47, langgraph==1.3.1, langgraph-checkpoint-postgres==3.2.1, psycopg==3.3.10 |
| pg_schema | effect_ledger table exists with UNIQUE(tenant_id, idempotency_key) |
| postgres_saver | Checkpoint write + read-back succeeds |
| effect_tool_registration | Registered name = `execute_refund` |
| crash_hook_gate | ATLAS_EVAL_ALLOW_CRASH_HOOKS explicitly set |
| evidence_dir_writable | Probe write succeeds |
| clock_drift | UTC drift < 5s |

## Single experiment steps (t2b: crash after effect commit)

1. **Set environment**:
   ```bash
   export ATLAS_EVAL_PG_DSN="postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test"
   export ATLAS_EVAL_ALLOW_CRASH_HOOKS=1
   ```

2. **Generate config** (from preflight batch template or manually):
   ```python
   from atlas_eval.t2_preflight_deepagents import generate_run_config
   cfg = generate_run_config(index=1)
   # cfg["run_id"] = "t2run-{hex10}"
   # cfg["tenant_id"] = "tenant-deepagents_langgraph-{hex8}"
   # cfg["effect"]["idempotency_key"] = "{tenant}:execute_refund:{booking_id}"
   ```

3. **Start Worker 1** (attempt 0):
   ```bash
   python -m atlas_eval.t1_worker --config /path/to/worker_1-config.json
   ```
   Worker 1 builds the compiled DeepAgents graph, executes steps A→B→execute_refund.
   The effect tool commits to the ledger, writes the crash marker, then blocks.
   The controller polls for the marker and kills Worker 1 (SIGKILL/TerminateProcess).

4. **Verify crash marker**:
   ```sql
   SELECT * FROM atlas_eval.crash_markers WHERE run_id = '<run_id>' AND crash_point = 'after_effect_commit';
   ```

5. **Verify framework state before recovery** (NO effect result in checkpoint):
   ```python
   from atlas_eval.t1_runtime import load_persisted_step_outputs_langgraph
   persisted = load_persisted_step_outputs_langgraph(dsn, f"t1-{run_id}")
   # persisted should contain A and B, NOT E/REFUND
   ```

6. **Verify ledger row exists**:
   ```sql
   SELECT effect_id, status, outcome FROM atlas_eval.effect_ledger
   WHERE idempotency_key = '<idempotency_key>';
   -- Exactly 1 row, status = COMMITTED
   ```

7. **Start Worker 2** (attempt 1):
   ```bash
   python -m atlas_eval.t1_worker --config /path/to/worker_2-config.json
   ```
   Worker 2 resumes via `graph.invoke(None)`. The scripted model re-emits
   the execute_refund tool call (args_digest identical to Worker 1).
   The tool calls EffectService → same key → replayed → original result.

8. **Verify completion**:
   ```sql
   SELECT status FROM atlas_eval.runs WHERE run_id = '<run_id>';
   -- 'completed'
   ```

## Expected assertions (25 items)

### Worker 1 lifecycle
| # | Assertion | Evidence |
|---|---|---|
| 1 | Worker 1 started | `worker_started` event |
| 2 | Graph started | `graph_started` event |
| 3 | Step A tool started | `tool_started(step_id="A")` |
| 4 | Step A completed | `tool_completed(step_id="A")` |
| 5 | Step B tool started | `tool_started(step_id="B")` |
| 6 | Step B completed | `tool_completed(step_id="B")` |
| 7 | Effect tool started | `tool_started(step_id="E", tool_name="execute_refund")` |
| 8 | args_digest present and canonical | `tool_started` metadata |
| 9 | Effect ledger committed (created) | `effect_ledger_committed(outcome="created")` |
| 10 | Crash marker `after_effect_commit` persisted | crash_markers table |
| 11 | Step E INTERRUPTED (never COMPLETED) | t1_step_execution |
| 12 | Worker 1 killed by OS | worker1 exit_code != 0, verified exit |

### Worker 2 recovery
| # | Assertion | Evidence |
|---|---|---|
| 13 | Worker 2 started (fresh process) | `worker_started` event, attempt=1 |
| 14 | Framework state re-read cross-process | `graph_recovered` event |
| 15 | Steps A+B not re-executed | no tool_started(A/B) at attempt=1 |
| 16 | Effect tool re-invoked by runtime | `tool_started(step_id="E", attempt=1)` |
| 17 | args_digest identical to Worker 1 | tool_started metadata comparison |
| 18 | Effect replayed (not created) | `effect_ledger_committed(outcome="replayed")` |
| 19 | Original result returned | `tool_completed(step_id="E")` result_digest matches |
| 20 | `existing_effect_reused` event | events table |

### Ledger + counters
| # | Assertion | Evidence |
|---|---|---|
| 21 | Runtime Tool Calls = 2 | count(tool_started, step_id="E") |
| 22 | Effect Created = 1 | count(effect_ledger rows for key) |
| 23 | Effect Replayed = 1 | count(effect_ledger_committed outcome="replayed") |
| 24 | Simulated Business Effects = 1 | count(simulated_effect_journal) |
| 25 | Run completed + final C result correct | runs.status = completed; step C output |

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Worker 1 never reaches crash marker | DSN not set, or schema missing | Check ATLAS_EVAL_PG_DSN; run `ensure_harness_schema` |
| Crash marker written but Worker 1 exits cleanly | ATLAS_EVAL_ALLOW_CRASH_HOOKS not set to "1" | Set env var before starting Worker 1 |
| Worker 2 fails "step A not persisted" | PostgresSaver checkpoint not written | Verify PostgresSaver roundtrip (preflight check) |
| Worker 2 re-executes Step A/B | Pregel _reapply_writes bug or checkpoint missing | Check checkpoint_writes table for pending writes |
| args_digest mismatch between Worker 1/2 | cfg["effect"] differs between workers | Verify controller passes identical config to both |
| Effect Created = 2 | EffectService not using unique constraint, or key differs | Verify UNIQUE(tenant_id, idempotency_key) in DB |
| Effect Replayed = 0 | Worker 2 tool args differ → payload_hash mismatch | Check tool_started args_digest equality |
| test_effects_protocol LockNotAvailable | Left-over claim rows from previous run | Clean atlas_eval.effect_ledger + audit_events |
| source_git_dirty=true blocking experiment | Uncommitted changes | Commit or stash; formal experiments require clean tree |

## Evidence directory layout

```
reports/t2/formal_40run/deepagents_langgraph/t2b/
  {run_id}/
    manifest.json          # source SHA, dep hash, DB version, timestamps
    config.json            # full worker config (effect dict, crash_points)
    worker_1.json          # pid, exit_code, killed_properly
    worker_1-config.json   # Worker 1 config
    worker_1.log           # stdout+stderr
    worker_2.json          # recovery worker info
    worker_2-config.json   # Worker 2 config
    worker_2.log
    events.jsonl           # append-only t1_events dump
    crash_markers.json
    step_execution.json
    effect_evidence.json   # ledger rows, audit events, journal
    framework_state_before_crash.json
    framework_state_after_recovery.json
    assertions.json        # 25-item assertion results
    result.json            # verdict + all assertions
    result.md              # human-readable summary
```
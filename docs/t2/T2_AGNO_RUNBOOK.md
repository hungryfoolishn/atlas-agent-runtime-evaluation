# T2 Agno Runbook — Formal Experiment Operations (window 3)

Scope: the **Agno** candidate only. Companion to
`docs/t2/T2_RUNTIME_CONTRACT_V1.md` (frozen) and the Phase 2 gate report.
Tooling: `src/atlas_eval/t2_preflight_agno.py`; tests:
`tests/test_t2_preflight_agno.py`.

---

## 1. Single experiment: step-by-step

One T2 Agno experiment = scenario `t2b` (target-window crash + recovery),
executed by the real runtime (`atlas_eval.t1_worker`) under the frozen
T2 Runtime Contract V1.

1. **Pre-flight** (must be all-PASS before any run):

   ```bash
   python -c "from atlas_eval.t2_preflight_agno import run_preflight; \
              import json; print(json.dumps(run_preflight(), indent=2))"
   ```

   Checks: agno version freeze (3.3.2), PostgresDb session-store round
   trip, durable-queue readiness incl. deployment affinity, execute_refund
   tool registration, crash-hook env gating, session-id formula.

2. **Run the scenario** (master-controlled; never ad hoc):

   ```bash
   python -m atlas_eval.t2_controller --candidate agno --scenario t2b \
       --tenant tenant-t2formal   # actual CLI per t2_controller
   ```

   Evidence lands in
   `reports/t2/.../<candidate>/t2b/t2run-{hex}/`
   (`manifest.json`, `config.json`, `worker_1/2.json`, logs,
   `events.jsonl`, `crash_markers.json`, framework state before/after,
   `effect_evidence.json`, `assertions.json`, `result.json`).

3. **Audit the durable queue** (this run):

   ```bash
   python -c "from atlas_eval.t2_preflight_agno import audit_durable_queue; \
              import json; \
              print(json.dumps(audit_durable_queue('t2run-XXXXXXXXXX'), indent=2))"
   ```

4. **Recovery reference chain** (if the audit needs drill-down):

   ```bash
   python -c "from atlas_eval.t2_preflight_agno import resolve_recovery_reference_chain; \
              from atlas_eval.pg import connect; \
              import json; \
              print(json.dumps(resolve_recovery_reference_chain(connect(), 'agno_eval', 't2run-XXXXXXXXXX'), indent=2))"
   ```

## 2. Run config (frozen shape)

Built by `build_t2_formal_run_config(...)` — byte-identical effect block
with the DeepAgents candidate; Agno identifiers are derived, not stored:

| Field | Value |
|---|---|
| `run_id` | `t2run-{hex10}` (controller; contract §6) |
| `session_id` | `t2-{run_id}` → `t2-t2run-…` (single prefix, no `t2-t2-`) |
| `effect` | `{booking_id, refund_amount, currency, reason, idempotency_key, operation_id}` |
| `idempotency_key` | `{tenant}:execute_refund:{booking_id}` (frozen) |
| `operation_id` | `{run_id}-refund-1` (never the key itself) |
| accept job | idempotency_key `{run_id}:accept`, `deployment_id={worker_id}` |
| recovery job | idempotency_key `{run_id}:recovery:{attempt}`, payload.references → original job + session |

Concurrent batches use tenant `tenant-{candidate}-{uuid}` so idempotency
keys never collide across runs (master-approved).

## 3. Expected assertions (per run)

Contract §4 counters, verified by `t2_controller` assertions plus the
queue audit:

- Runtime Tool Calls = 2 (`tool_started(E)` on attempt 0 and 1 with
  **identical args_digest**);
- Effect Created = 1 (`effect_created` audit), Effect Committed = 1,
  Effect Replayed = 1 (`effect_replayed` audit);
- Simulated Business Effects = 1 (`simulated_effect_journal` row);
- Worker 1 kill = 1 (marker `after_effect_commit` durable BEFORE kill,
  verified non-zero exit);
- `step_execution(E, attempt 0)` stuck **RUNNING** (never COMPLETED);
- Worker 2 recovery = 1 (new OS process, same run identity);
- step E attempt 1 COMPLETED with `output_hash = result_digest`;
- Final runtime status = completed;
- **Queue audit**: original job `failed` + `max_attempts=1` +
  attempt >= max_attempts (structurally not reclaimable); recovery job
  `completed` with `payload.references.original_job_id` == original job id
  and same session_id.

## 4. Failure troubleshooting

| Symptom | Likely cause | Action |
|---|---|---|
| `claim_job did not return this run's accept job within …s (polls=…)` | claim starvation/visibility | check `queue_claim_foreign` events; verify jobs table `deployment_id` stamps; re-run |
| `queue rejected job: duplicate` | accept idempotency_key already used (run_id reuse) | new run_id (controller generates `t2run-{hex}`) |
| worker 2 `original queue job not terminal-failed: missing` | worker 1 never claimed/enqueued (earlier failure) or sweep did not run | inspect worker 1 log + `crash_markers`; re-run after pre-flight |
| marker missing / timeout on `after_effect_commit` | crash hook not armed: `ATLAS_EVAL_ALLOW_CRASH_HOOKS=1` missing in worker env, or tool never reached the effect step | check worker 1 log for `crash_point_reached`; verify `check_crash_hook_gating` |
| `effect_result_absent_before_recovery=false` | effect result leaked into session before the kill (window broken) | STOP — do not use this run; check tool ordering (tool return vs service terminal commit) |
| audit `original_not_reclaimable=false` | job still `queued`/`running`, sweep+settle did not happen | run `agno_job_after_loss` path (t1_controller) / check sweeper logs |
| `PayloadConflictError` in tool | idempotency key reused with different payload (tenant reuse across concurrent batches) | new tenant per concurrent batch (`tenant-{candidate}-{uuid}`) |
| session shows step E completed before crash | session persistence happened pre-kill (framework upgrade changed run-commit timing) | STOP; report to master (runtime semantics change) |

## 5. Concurrency guarantee (window 3 claim fix)

`claim_job(worker_id)` is a GLOBAL claim in Agno 3.3.2: concurrent agno
runs steal each other's just-enqueued jobs, bricking the victim
(`max_attempts=1` budget consumed by the thief). The worker therefore
stamps every job `"deployment_id": {worker_id}` and claims with the same
deployment (`_claim_own_job`):

- claims are deterministic per run (framework-native affinity);
- a foreign NULL-deployment claim is recorded as a `queue_claim_foreign`
  event (transparency) and never accepted;
- bounded poll (`CLAIM_POLL_TIMEOUT_S`) with `claim_poll_attempts`
  recorded on the claim event.

Regression evidence: `tests/test_t2_preflight_agno.py`
(`test_concurrent_claim_*`, `test_claim_affinity_beats_fifo_order`,
`test_foreign_claim_is_recorded_not_accepted`,
`test_claim_timeout_when_own_job_missing`).

## 6. Known limitations

- The audit reads framework tables directly (SELECT only) — no writes.
- `audit_durable_queue` does not probe-claim against the live queue
  (structural reclaimability check only) to avoid consuming unrelated
  queued jobs; a probe mode can be added behind an explicit flag.
- The pre-flight session/queue checks run against throwaway schemas
  (`agno_eval_{hex}`) and leave empty tables behind (harmless).

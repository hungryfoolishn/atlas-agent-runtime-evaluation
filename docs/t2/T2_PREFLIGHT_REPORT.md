# T2 Preflight Report — Runtime Side-Effect Idempotency & Crash Window Readiness

**Verdict: `T2_PREFLIGHT_PASSED_WITH_LIMITATIONS`**

- Git base: `0bb23ae` (T1 accepted, 40/40 runtime-integration runs) → audit run on the tree containing this report.
- Machine-readable audit: `reports/t2/preflight/audit.json` (+ `audit_summary.md`).
- PostgreSQL 16.16 local test instance; no real supplier APIs; no real side effects.

## 1. Code baseline audit (actual call chains)

| Asset | Location | Status |
|---|---|---|
| Effect Ledger | `src/atlas_eval/effect_ledger.py` (`EffectLedger.commit/lookup_by_key/lookup_by_operation/effects`, `PayloadConflict`) | present, protocol semantics verified live |
| Ledger schema | `atlas_eval.effect_ledger` + `UNIQUE (tenant_id, idempotency_key)` | verified in DB |
| Crash controller | `src/atlas_eval/t1_controller.py` (Popen kill, verified exit, marker-before-kill) | reused by T2 |
| Worker entry | `src/atlas_eval/t1_worker.py` (real runtime execution) | reused by T2 |
| DeepAgents tools | `src/atlas_eval/t1_runtime.py::build_langgraph_tools` (real graph tools) | T1 verified |
| Agno tools | `src/atlas_eval/t1_runtime.py::build_agno_tools` (real Agent tools) | T1 verified |
| Legacy persistence window | `src/atlas_eval/worker_proc.py` + `CrashPoint.AFTER_EFFECT_COMMIT` (M2 preflight evidence) | exists, persistence-primitive scope |
| **Runtime `after_effect_commit` window** | **NOT YET in `t1_runtime.py` tools** | **to be implemented in T2 Runtime Integration** |
| Runtime effect/idempotency wiring | **NOT YET in `t1_worker.py`/`t1_runtime.py`** | **to be implemented in T2 Runtime Integration** |

## 2. Effect Ledger audit

- Idempotency key: Harness-generated (`{tenant}:{action}:{resource}`), stable
  across Worker 1/2 (run config), bound to tenant + action + resource.
  Random-per-call keys do NOT exist in the ledger path.
- Payload hash: sha256 over `json.dumps(payload, sort_keys=True)`; key-order
  stable; int/float distinction documented as a caller responsibility.
- Transaction boundary: ledger row + audit events commit in one connection
  transaction; the SIMULATED business effect is the same row's result —
  atomic for the simulation, explicitly NOT a claim about real providers.
- Concurrency: `INSERT ... ON CONFLICT (tenant_id, idempotency_key) DO
  NOTHING` + re-read; verified live (M2 preflight concurrent test, re-verified
  in this audit).
- Result reuse: replay path returns the ORIGINAL persisted result (verified).
- Unknown outcome: non-committed rows refuse retry with a reconciliation
  message (verified live); formal PENDING/UNKNOWN states are not modeled yet
  (limitation, acceptable for entering Runtime Integration).

## 3. Crash window readiness

- Window `effect committed → ledger committed → worker killed → tool result
  not returned → runtime state not persisted`: **achievable in both
  runtimes** by placing the marker write inside the effect tool immediately
  after `EffectLedger.commit()` returns and before returning the result.
- The runtime-version injection point does NOT exist yet in `t1_runtime.py`;
  it is the first implementation task of T2 Runtime Integration. The legacy
  persistence-primitive window (`worker_proc.py`) already demonstrated the
  kill semantics (M2 evidence).

## 4. Runtime integration analysis (both candidates)

- DeepAgents: effect tool joins the compiled graph tools; the scripted model
  re-issues the tool call after `graph.invoke(None)`; LangGraph super-step
  replay may re-invoke the effect tool — the ledger replay path returns the
  original result, so a re-invocation is safe and observable.
- Agno: effect tool joins `Agent.run()` tools; recovery is run-level
  (Harness-provided recovery job); the effect tool re-invocation follows the
  same ledger replay path. Agno's `max_attempts=1` terminal-fail is
  framework-native; the recovery job is Harness-provided — kept explicit.

## 5. Risks (not hidden)

1. Ledger and business effect share one transaction only for the SIMULATED
   tool; real providers need outbox/reconciliation.
2. A provider executing a side effect before the ledger row exists cannot be
   proven idempotent from local state alone.
3. Runtime checkpoints never prove external exactly-once.
4. LangGraph node/tool replay and Agno run-level recovery can re-invoke other
   read tools — acceptable (read-only) but must stay observable.
5. Idempotency keys must stay tenant/resource-scoped; cross-tenant reuse is
   forbidden by the unique constraint (tenant in key + constraint).
6. Payload binding requires stable serialization (numeric normalization).

## 6. Blockers for Runtime Integration

None blocking. Implementation tasks (next phase):

1. Add `execute_refund` effect tool (ledger-integrated) to both runtimes.
2. Add `after_effect_commit` crash injection inside that tool.
3. Wire `idempotency_key`/`payload` from run config into the scripted tool
   call args for both candidates.
4. Emit `effect_rejected` audit events on payload conflicts.
5. Implement scenarios A–D and the formal 40-run batch (10 per candidate per
   scenario pair: target-window crash + negative suite).

## 7. Related tests

- `tests/test_preflight_postgres.py` — ledger semantics (created/replayed,
  conflict, concurrency) — PASS locally, SKIPPED in CI without PostgreSQL.
- `tests/test_t2_preflight.py` — protocol table + payload-hash stability —
  PASS locally, SKIPPED in CI without PostgreSQL.
- Full suite at time of writing: 24/24 PASS local.

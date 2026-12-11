# T2 Runtime Integration Plan (consolidated from specialist audits)

## Phase 0 — protocol completion (blocking prerequisites)

1. State machine: implement PENDING (written before the business call) and
   UNKNOWN (outcome unverifiable) write paths; add a reconciliation
   close-loop (query pending/unknown → resolve → COMMITTED → replay works);
   end-to-end test the close-loop (today only the "refuse" side is tested).
2. Hash unification: single canonical `payload_hash` function for runtime
   tools + controller; document numeric normalization; optionally have the
   ledger recompute the hash for binding verification.
3. Audit completeness: `effect_rejected` on PayloadConflict; document the
   audit-vs-effect atomicity convention.
4. Decide the fate of `store.py::EvaluationStore.record_effect` (SQLite,
   second implementation) — deprecate or align.

## Phase 1 — DeepAgents + LangGraph wiring

Files (from 3号 audit, minimal scope):
1. `src/atlas_eval/t1_runtime.py::build_langgraph_tools` — add
   `execute_refund_tool`: args carry `idempotency_key` + `payload` (from
   `ctx.cfg`, stable across workers); compute hash with the canonical
   function; `EffectLedger.commit()`; created → execute simulated effect;
   replayed → return original result; conflict → raise.
2. Same tool: after `commit()` returns COMMITTED and before returning the
   result to the graph — write `after_effect_commit` marker (own transaction)
   then `ctx.wait_for_kill()`.
3. `build_scripted_tool_call_model` — emit the `execute_refund` tool call
   with the idempotency args (replace hardcoded `{}`).
4. `t1_controller.py` — T2 scenario with `crash_point=after_effect_commit`;
   assertions: effect_count==1, result reuse, framework state before recovery
   does NOT contain the tool result (fix the gap 2号 found), after recovery
   the result appears while the effect count stays 1.

Framework facts already verified (3号):
- Committed task writes are NOT re-executed on resume; unfinished tasks are
  replayed (Pregel source audit). One tool call per super-step in this design.
- `graph.invoke(None)` re-issues the pending tool call; the ledger replay path
  makes re-invocation safe and observable.
- No harness path calls business functions outside the runtime.

## Phase 1 — Agno wiring

Files (from 4号 audit, minimal scope):
1. `src/atlas_eval/t1_worker.py::run_agno_worker` — put ledger/tenant/
   idempotency config into `T1RuntimeContext`.
2. `src/atlas_eval/t1_runtime.py::build_agno_tools` — add `execute_refund`
   tool (same ledger protocol); `created` branch carries the
   `after_effect_commit` crash point before returning.
3. `build_agno_scripted_model` — effect-step tool call args carry
   `idempotency_key + payload`.
4. Decide on the session_id double prefix (`t1-` + run_id already prefixed)
   — normalize or document.
5. Recovery: original job terminal-failed (framework sweep) → Harness
   recovery job (explicit attribution) → remaining steps re-run → effect tool
   takes the ledger replay path → exactly one simulated effect.
- Note: an interrupted Agno run leaves NO session run row (t1b evidence), so
  progress recovery correctly re-executes the interrupted step; the ledger
  replay path guarantees the effect is not duplicated.

## Phase 2 — formal experiments

- Scenarios A–D per candidate (docs: scenarios A first-run, B target-window
  crash, C recovery+reuse, D negative suite incl. concurrent same-key).
- Version-traceability protocol unchanged: commit implementation first
  (Phase A), refuse dirty tree, bind all runs to one SHA (Phase B), archive
  invalidated batches.
- 40-run batch (10 per candidate per scenario: B-window + C-recovery pair
  counts as one experiment; D negative suite executed as dedicated tests).
- Evidence: reports/t2/runtime_integration/<candidate>/<scenario>/<run_id>/
  with manifest (source SHA, dirty, dep lock hash, db version), worker logs,
  events, ledger/job rows, framework-state before/after, assertions, result.

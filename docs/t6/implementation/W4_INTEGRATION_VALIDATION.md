# T6 Phase 1 W4 — Cross-Runtime Integration Validation

Status: **IMPLEMENTED (W4)** — independent cross-runtime validation only. No
W1 core, W2 DeepAgents, W3 Agno, T1–T5 semantics or historical reports were
modified. No formal experiment was run.

- Branch: `codex/t6-phase1-w4-integration`
- Base: `git merge --no-ff codex/t1-t6-evaluation-harness` (clean merge of the
  integrated W1+W2+W3 implementation; no conflicts; frozen semantics merged
  unchanged).

## 1. Files changed

| File | Change |
|---|---|
| `tests/test_t6_phase1_integration.py` | NEW — 16 cross-runtime integration tests (real DeepAgents compiled graph + real Agno `Agent.run()` + real PostgreSQL). |
| `docs/t6/implementation/W4_INTEGRATION_VALIDATION.md` | NEW — this document. |

No evidence artifacts were required; all evidence is database state asserted
in the tests themselves.

## 2. Test discipline

- Every test drives the REAL runtime entry points:
  - DeepAgents: `build_deepagents_graph(...)` compiled graph with the real
    `BudgetGuardMiddleware` (`wrap_model_call`/`wrap_tool_call`), invoked
    through `BudgetRuntime.invoke(...)`.
  - Agno: real `Agent.run()` over `BudgetGuardedModel` (model seam) and
    `make_budget_tool_hook` (tool seam) via `build_guarded_agno_agent`.
- Scripted deterministic models simulate ONLY the provider boundary (usage
  metadata present/absent, provider errors, fallback). The budget guards,
  `BudgetService`, ledger, idempotency keys, state machine triggers, RLS and
  audits are the real frozen implementations — never bypassed.
- All assertions on reservations, state, usage records, approval rows, effect
  rows and audit events are read back from real PostgreSQL
  (`ATLAS_EVAL_PG_DSN`), tenant-scoped via the RLS GUC.
- Denied operations always have absence assertions (provider/tool not invoked,
  no reservation row, no effect row, approval not consumed, denial audited).

## 3. Matrix coverage

| Phase 1 requirement | Test(s) | Key DB/absence evidence |
|---|---|---|
| Same BudgetService + state semantics across runtimes | `test_shared_budget_state_semantics_across_deepagents_and_agno` | Same policy catalog/tenant pool; identical `used/committed` math per dimension and scope; admission invariant `reserved+committed-released=used` on every ledger row; `provider_report` token actuals equal on both runtimes; identical audit-kind sets; tenant ledger aggregates both runs. |
| Model-call precheck/exhaustion (both) | `test_model_call_precheck_and_exhaustion_in_both_runtimes` | Run-scope `model_call` ledger = 1; second call denied `MODEL_CALL_BUDGET_EXHAUSTED` before the provider (`model.calls == 0` / `invoke_count == 0`); denial audited; no reservation row for the denial. |
| Tool-call precheck/exhaustion (both) | `test_tool_call_precheck_and_exhaustion_in_both_runtimes` | First tool call reserves/settles `tool_call` = 1; second call returns structured `budget_refusal` ToolMessage (DeepAgents) / stopped run (Agno) and the tool never executes again; denial audited. |
| Provider-reported vs estimated vs UNKNOWN usage | `test_provider_reported_and_estimate_fallback_usage_both_runtimes`, `test_unknown_outcome_keeps_estimate_and_denies_new_work_both_runtimes` | `provider_report` actuals match provider usage (`approximate=false`); missing usage settles `estimate_fallback` at the estimate (`approximate=true`, never zero); provider interruption leaves `UNKNOWN` rows with `unknown_keep_estimate` and no actual; the occupied pool denies all NEW work (`TOKEN_BUDGET_EXHAUSTED`, provider not called). |
| Idempotent usage + conflicting payload rejection | `test_idempotent_usage_and_conflicting_payload_rejection` | Settlement/usage replay returns the original `usage_id` with no new usage row; conflicting actual rejected `budget_usage_conflict` + audited; ledger unchanged; `approval_token`-shaped detail rejected `budget_detail_redacted`; verified for DeepAgents- and Agno-produced reservations. |
| Retry/fallback/replay does not double-count | `test_agno_queue_retry_and_fallback_do_not_double_count`, `test_deepagents_crash_replay_reuses_same_budget` | Agno queue retry replays the SAME reservation ids with no new `budget_reserved` audits; fallback primary stays `UNKNOWN` (no refund), fallback commits provider usage, `retry` metered exactly once; DeepAgents checkpoint replay hits `BUDGET_RECONCILIATION_REQUIRED` with zero provider calls, then completes reusing the same rows. |
| Worker crash/recovery/queue retry reuses `(tenant_id, run_id)` | `test_deepagents_crash_replay_reuses_same_budget`, `test_agno_worker_crash_recovery_reuses_same_budget`, metering test recovery section | Fresh runtime re-resolves the same `budget_id` (`bg:<tenant>:<run>`); Agno lease reclaim → UNKNOWN → conservative sweep commits at estimate (`approximate=true`); no budget reset or refund. |
| Concurrent workers/runs, shared tenant budget | `test_concurrent_workers_share_tenant_budget_across_runtimes` | 4 concurrent workers (2 DeepAgents + 2 Agno) against tenant `model_call` limit 2: exactly 2 winners (provider called once), 2 losers (provider never called, zero reservations, `MODEL_CALL_BUDGET_EXHAUSTED` audited per run); tenant ledger exactly 2. |
| Cross-tenant isolation under RLS | `test_cross_tenant_isolation_under_rls` | Tenant-scoped sessions see 0 foreign rows in `budget_state` / `budget_reservations` / `budget_usage_records` / `audit_events`; foreign ledger `UPDATE` is a no-op (FORCE RLS); unresolvable context fails closed `budget_context_rejected`. |
| Missing principal/context fails closed | `test_missing_principal_and_context_fail_closed_both_runtimes` | DeepAgents: `budget_invocation_missing_principal` / `budget_invocation_context_missing` before any work, zero reservations; Agno: run errors with zero provider calls, `budget_context_rejected` audit `missing_principal`. |
| Metering persistence failure fails closed | `test_metering_persistence_failure_fails_closed_both_runtimes` | DeepAgents: run raises `budget_metering_failed`, holds stay `RESERVED` (pool occupied, `actual_amount IS NULL`, zero `budget_settled` audits); Agno: run fails, best-effort `UNKNOWN` keeps the estimate; recovery commits at estimate — never zeroed, never bypassed. |
| Side-effect denied after exhaustion without consuming approval/effect | `test_side_effect_denied_after_exhaustion_deepagents`, `test_side_effect_denied_after_exhaustion_agno` | Real T5 request + approval; read-only call consumes the last `tool_call` budget; the refund call is denied BEFORE the T5/T2 chain (`TOOL_CALL_BUDGET_EXHAUSTED` audited); approval row still `APPROVED` with `consumed_effect_id IS NULL`; zero `effect_ledger` and `simulated_effect_journal` rows; tool execution counter empty; Agno ordering evidence shows T4 decision ids before tool-scope `budget_reserved` ids. |
| T5 P2 regression constraints | `test_t5_p2_regression_constraints` | P2-01: reservations == `budget_reserved` audits, committed == `budget_settled` audits, tenant/run attribution on every audit; audit failure rolls back the reservation (no ledger row, no state delta). P2-02: direct terminal `COMMITTED` INSERT rejected, `UNKNOWN → RESERVED` rejected, `COMMITTED → RELEASED` rejected by DB triggers. P2-03: dict handles and forged `BudgetReservation` constructions are refused (typed server handles only). |

## 4. Runtime test evidence (16 tests, real PostgreSQL)

Command (PowerShell, from the worktree root):

```powershell
$env:ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test'
$env:PYTHONPATH='<worktree>\src'
D:\all\pythoncode\atlas-agent-runtime-evaluation\.venv\Scripts\pytest.exe -q `
  tests/test_t6_budget_core.py `
  tests/test_t6_deepagents_budget.py `
  tests/test_t6_agno_budget.py `
  tests/test_t6_phase1_integration.py
# 70 passed in 16.91s  (54 W1/W2/W3 targeted + 16 W4 integration)
```

The W4 suite alone was run three additional times to check the
race-sensitive concurrency test: `16 passed` each run.

## 5. Documented interpretation points and limitations

- Scripted models replace the network provider only. Everything behind the
  provider boundary (guards, reservation, ledger, idempotency, triggers, RLS,
  audits) is the real implementation.
- Harness token estimates differ by design: DeepAgents guard uses an explicit
  harness estimate of 3; Agno uses the server policy estimate of 512 for
  `estimate_fallback` paths. `used_amount` math is estimate-invariant
  (`reserved + committed - released`), asserted explicitly.
- DeepAgents recovery replays settle idempotently against the same
  reservation rows; an interrupted call confirmed NOT executed is released,
  so run-scope usage stays at the executed call's usage only (frozen W1
  semantics, asserted in the crash/replay test).
- The Agno side-effect test wires the frozen T4 approval-candidate
  pass-through (L5 `approval_required` with credentials is not final; T5
  validates them server-side). The denial occurs at the budget seam BEFORE
  T5/T2, which is exactly the frozen order the test asserts.
- Skips are NOT passes: the suite runs only with a reachable
  `ATLAS_EVAL_PG_DSN`.

# T6 Phase 1 W1 — Budget Core Implementation

Status: **IMPLEMENTED (W1)** — no T6 formal experiment was run; historical
reports untouched.

- Branch: `codex/t6-phase1-w1-budget-core`
- Base: `4447732` (T6 Phase 1 baseline)
- Frozen inputs: `docs/t6/T6_BUDGET_PROTOCOL_V1.md`,
  `T6_RUNTIME_INTEGRATION_CONTRACT_V1.md`, `T6_BUDGET_STATE_MACHINE.md`,
  `T6_BUDGET_DATABASE_SCHEMA.md`, `T6_BUDGET_TEST_MATRIX.md`,
  `T6_RISK_REGISTER.md`, `docs/t6/T5_P2_TO_T6_MAPPING.md`

## 1. Files changed

| File | Change |
|---|---|
| `src/atlas_eval/budget_schema.py` | NEW — frozen budget schema migration (tables, constraints, triggers, indexes), applied as an ordered step from `ensure_harness_schema` BEFORE `_apply_rls_policies`. |
| `src/atlas_eval/pg.py` | Wires `apply_budget_schema` into the existing idempotent migration path (after M9, before `_check_no_unknown_tenants`/RLS re-apply). No T1–T5 semantics touched. |
| `src/atlas_eval/budget.py` | NEW — the single public `BudgetService` + frozen dataclasses/exceptions. |
| `tests/test_t6_budget_core.py` | NEW — real-PostgreSQL W1 core suite (24 tests). |
| `docs/t6/implementation/W1_BUDGET_CORE_IMPLEMENTATION.md` | NEW — this document. |

## 2. Database schema (frozen document compliance)

- `budget_policies`: immutable platform catalog, no `tenant_id` column
  (RLS-exempt by design), `per_tool_call` requires `tool_id`,
  `UPDATE`/`DELETE` rejected by trigger (`T5 P2-02` analog for catalog).
- `budget_state`: admission ledger per scope; `scope_type='tenant'` rows have
  `run_id IS NULL`, `'run'` rows carry the composite
  `(run_id, tenant_id) → atlas_eval.runs` FK (T3 identity preserved).
  Expression-unique index
  `(tenant_id, run_id, scope_type, dimension, COALESCE(tool_id,''))` plus a
  partial tenant-scope unique index (NULL `run_id` cannot participate in a
  unique index predicate-wise, so tenant rows get their own partial index).
  Identity columns are immutable via trigger; `lower(tenant_id) <> 'unknown'`
  is a hard CHECK.
- `budget_reservations`: state machine rows; unique
  `(tenant_id, idempotency_key)`; composite run FK; `per_tool_call` requires
  `tool_id`, `cost` requires `price_version`, `subagent` requires
  `parent_operation_id`.
- `budget_usage_records`: append-only (`UPDATE`/`DELETE` rejected by
  trigger), unique `(reservation_id, kind, measurement_source)`, redacted
  `detail_json` (service rejects approval/principal/payload-shaped keys).
- State machine triggers on BOTH insert and update (T5 P2-02 hardening):
  direct inserts may only create `RESERVED` with live owner fencing; the
  update trigger enforces the frozen transition table, terminal immutability,
  complete COMMITTED/RELEASED/UNKNOWN metadata and rejects
  `COMMITTED → RELEASED` refunds and `UNKNOWN → RESERVED` retries.
- RLS: `budget_state`, `budget_reservations`, `budget_usage_records` carry
  `tenant_id NOT NULL` and therefore join the frozen
  `_apply_rls_policies` sweep automatically (ENABLE + FORCE + policy probe
  tested).

## 3. Accounting semantics (one documented interpretation point)

The frozen admission invariant is
`reserved_amount + committed_amount - released_amount + :new_estimate
<= limit_value`. To keep that invariant exact, W1 uses:

- reserve: `reserved_amount += estimated` (live hold);
- settle COMMITTED: `committed_amount += actual`,
  `released_amount += estimated` (hold converts into consumption);
- release / conservative sweep conversion: `released_amount += estimated`;
- UNKNOWN: no ledger change (hold stays frozen in `reserved_amount`).

This never decrements `reserved_amount`, so finished reservations net out of
`reserved + committed - released` exactly once and refunds are credited back
exactly once. The service re-checks the invariant with a guarded
`UPDATE ... WHERE ... <= limit_value` under both row locks (no
check-then-charge).

## 4. Transaction shapes

- **Reserve** (one transaction): `SET LOCAL lock_timeout` (parameterized via
  `set_config`), transaction-local RLS tenant context, server deadline check,
  `FOR UPDATE` on the run-scope ledger row then the tenant-scope ledger row
  (frozen deterministic lock order), run + tenant headroom checks, live
  concurrency counting, retry-gating (`attempt N settled before N+1`),
  idempotent `INSERT ... ON CONFLICT (tenant_id, idempotency_key) DO
  NOTHING` BEFORE any ledger update, guarded ledger updates, same-transaction
  `budget_reserved` audit. Lock-timeout retries are bounded; exhaustion is
  `fail-closed` with an audited `budget_denied` row.
- **Settle / release / mark-unknown** (one transaction each): fenced
  `owner_token + claim_epoch` guarded UPDATE, usage record insert, ledger
  deltas for run + tenant rows, same-transaction audit
  (`budget_settled` / `budget_released` / `budget_reconciled`). Audit failure
  rolls back the state mutation.
- **Reconcile / sweep** (one transaction per reservation): verifier-gated
  `UNKNOWN → COMMITTED` / `UNKNOWN → RELEASED`, `inconclusive` stays UNKNOWN
  with audit only; conservative sweep commits expired UNKNOWN holds at
  estimate with `approximate=true` (`sweep_keep_estimate`); expired RESERVED
  leases are reclaimed into UNKNOWN (epoch+1, no live owner claim) and are
  never released by the sweep.
- Denials (including `budget_context_rejected` and `budget_denied`) are
  audited after the admission transaction rolls back; if the denial audit
  itself fails, the audit failure is raised (fail-closed) instead of the
  typed denial.

## 5. Public interface (stable contract for W2/W3)

```python
from atlas_eval.budget import (
    BudgetService, BudgetContext, BudgetPolicy, BudgetState,
    BudgetReservation, BudgetSettlement, BudgetUsageRecord,
    BudgetError, BudgetExhausted,
    BUDGET_EXHAUSTED_REASONS, EXHAUSTION_REASON_BY_DIMENSION,
    MEASUREMENT_SOURCES, ALLOWED_TRANSITIONS, make_reservation_key,
    default_core_policies,
)

svc = BudgetService(conn)                      # or BudgetService.for_worker(...)
svc.ensure_policies(policies)                  # platform-only, idempotent
ctx = svc.create_budget_context(               # controller-only
    tenant_id=..., run_id=..., policy_id=..., policy_version=...,
    principal_id=...)
ctx = svc.resolve_budget_context(...)          # recovery by (tenant_id, run_id)
ctx = svc.get_budget_context(...)              # non-raising probe variant

res = svc.reserve(ctx, dimension=..., operation_id=..., idempotency_key=...,
                  owner_token=..., principal_id=..., tool_id=None,
                  parent_operation_id=None, estimated_amount=None,
                  price_version=None, owner_ttl_seconds=None)
svc.settle(res, measurement_source=..., actual_amount=..., detail=...)
svc.release(res, reason=..., measurement_source="owner_release")
svc.mark_unknown(res, reason=..., crash_reference=None)
svc.reconcile(res, outcome="confirmed_consumed" | "confirmed_not_executed"
              | "inconclusive", measurement_source=..., actual_amount=None)
svc.sweep_unknown(tenant_id=..., run_id=None, older_than_seconds=None)
svc.reclaim_expired_leases(tenant_id=..., run_id=None)
svc.report_usage(res, measurement_source=..., actual_amount=..., detail=...)
svc.get_budget_states(tenant_id=..., run_id=..., ...)
svc.get_reservation(tenant_id=..., reservation_id=...)
```

Guarantees for W2/W3:

- All handles are frozen dataclasses with a private server-construction
  marker; model/tool/job payload data can never mint or forge one
  (`budget_invalid_handle` on foreign construction).
- `reserve` with the same tenant-prefixed idempotency key returns the
  original reservation (`make_reservation_key` embeds tenant, run,
  dimension, operation, logical key and tool). `UNKNOWN` replays raise
  `BudgetExhausted(BUDGET_RECONCILIATION_REQUIRED)`.
- `BudgetExhausted` carries only frozen public reason codes
  (`MODEL_CALL_BUDGET_EXHAUSTED`, ..., `BUDGET_POLICY_MISSING`,
  `BUDGET_RECONCILIATION_REQUIRED`) plus `dimension`; `BudgetError` carries
  internal fail-closed codes (`budget_state_missing`,
  `budget_idempotency_conflict`, `budget_usage_conflict`,
  `budget_owner_fence`, `budget_context_rejected`, `budget_missing_usage`,
  ...). Runtime layers must treat both as deterministic refusals — never
  provider errors, never retryable budget bypasses.
- Missing usage is never settled as zero: `provider_report`/`executor_report`
  require `actual_amount`; estimate fallbacks settle at the reservation
  estimate with `approximate=true`; `zero_cache_hit` settles 0 explicitly.
- Denials never create reservations, effect rows or consume approvals (the
  service never touches `approval_requests`/`effect_ledger`).
- Recovery is keyed strictly by `(tenant_id, run_id)`; there is no
  create/reset path keyed by attempt/job/worker id.

## 6. Documented W1 limitations

1. `owner_release` is added to the internal measurement-source vocabulary for
   the fenced owner-release path the state machine requires ("owner releases
   an unexecuted hold"); the reason itself lives in the `budget_released`
   audit payload. All other sources are the frozen protocol list.
2. Operation-scope policy rows are catalog-only in W1; reservations always
   require BOTH run- and tenant-scope ledger rows (fail-closed otherwise).
3. The frozen `budget_policies` PK `(policy_id, policy_version, dimension,
   scope)` admits one `per_tool_call` row per policy version; additional
   per-tool policies must use new `policy_id`s until a contract amendment
   changes the PK.
4. Resolved (recovery) contexts expose ledger-backed limit projections; the
   authoritative estimate source for default estimates remains the immutable
   policy row (`reserve(..., estimated_amount=None)` requires the policy
   estimate to be positive).
5. Rate windows are stored in policy but not enforced (frozen: not authorized
   in Phase 1).

## 7. Test evidence (targeted, real PostgreSQL 16.16)

Command (PowerShell, from the worktree root):

```
$env:ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test';
$env:PYTHONPATH='<worktree>\src';
D:\all\pythoncode\atlas-agent-runtime-evaluation\.venv\Scripts\pytest.exe -q tests/test_t6_budget_core.py
```

Result: `24 passed` (repeat runs stay green: the migration and every service
path are idempotent; each test uses a fresh tenant/run/policy-version triple).

Coverage map (frozen matrix → tests):

| Control | Test |
|---|---|
| Policy/state creation, reserve, settle, release, ledger accounting | `test_context_creation_is_idempotent_and_tenant_scoped`, `test_reserve_settle_release_and_ledger_accounting` |
| Atomic concurrent reservation without overrun | `test_atomic_concurrent_reservation_never_overruns` |
| Same tenant two runs + tenant enforcement | `test_same_tenant_two_runs_share_tenant_budget` |
| Run-scope exhaustion, fail-closed, audited, no effect rows | `test_budget_exhaustion_is_fail_closed_and_audited` |
| Time deadline, concurrency, per-tool scoping | `test_time_budget_deadline_denies_new_reservations`, `test_concurrency_budget_denies_beyond_live_leases`, `test_per_tool_call_requires_tool_id_and_scopes_per_tool` |
| Idempotent usage + conflicting payload rejection | `test_usage_records_are_idempotent_and_conflicts_rejected` |
| Audit failure rollback (T5 P2-01 analog) | `test_audit_failure_rolls_back_state_mutation` |
| Terminal insert / illegal transition DB rejection (P2-02) | `test_terminal_insert_and_illegal_transition_rejected` |
| `'unknown'` tenant refusal + FORCE RLS probes | `test_unknown_tenant_is_rejected`, `test_budget_tables_are_force_rls` |
| UNKNOWN reconciliation (consumed/not-executed/inconclusive/sweep) | `test_unknown_reconciliation_paths`, `test_conservative_sweep_commits_expired_unknown_at_estimate`, `test_unknown_replay_never_creates_new_reservation`, `test_expired_lease_reclaim_goes_through_unknown` |
| Recovery/retry reuse, no reset, no second reservation | `test_recovery_reuses_same_run_budget_and_never_resets`, `test_retry_requires_previous_attempt_settled` |
| Missing tenant/principal/budget fail-closed; cost price version | `test_missing_principal_and_budget_fail_closed`, `test_cost_reservation_requires_frozen_price_version` |
| Cross-tenant denial | `test_cross_tenant_access_denied` |
| Default policy set / idempotency-key namespace | `test_default_policy_set_smoke` |

`git diff --check` is clean; no T2/T3/T4/T5 semantics, adapters, runtime
worker files or unrelated tests were modified.

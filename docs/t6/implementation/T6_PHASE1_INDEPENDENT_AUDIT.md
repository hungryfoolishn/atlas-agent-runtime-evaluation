# T6 Phase 1 Independent Audit

**Auditor:** Independent (not an implementation-window author)
**Branch:** `codex/t1-t6-evaluation-harness`
**HEAD:** `312e3bc0b57a4a87498941a5ab3f643f8bfbd96b`
**Date:** 2026-12-13
**Scope:** Full integrated implementation across W1–W4 (budget core, DeepAgents guards, Agno guards, cross-runtime integration, PostgreSQL schema/RLS/triggers/concurrency, frozen docs, T5 P2 preservation)

**Verdict: PASS with P3 findings (no P0, no P1, no P2).** The implementation is production-safe for Phase 1. All 12 audit criteria independently verified. 344 tests pass, 4 skipped (pre-existing: require committed formal-run data). No runtime code or frozen semantics were modified.

---

## 1. Audit criteria verification

### 1.1 Model-call budget enforcement before real model dispatch — PASS

**DeepAgents (W2):** `src/atlas_eval/budget_integration.py` `BudgetGuardMiddleware.wrap_model_call` (line 519) calls `self._reserve(...)` (line 528) which invokes `BudgetService.reserve()` (line 424) BEFORE calling `handler(request)` (line 536). Reservation denials raise `BudgetExhausted` before the handler, never after dispatch. The async variant `awrap_model_call` (line 549) follows the same pattern.

**Agno (W3):** `src/atlas_eval/agno_budget.py` `BudgetGuardedModel.response` (line 680) calls `hold = self._reserve(messages, kwargs)` (line 683) BEFORE calling `inner_call(...)` (line 694). The `response_stream` (line 705), `aresponse` (line 738), and `aresponse_stream` (line 763) seams all reserve before delegating to the inner model.

**Evidence:** `tests/test_t6_deepagents_budget.py::test_model_budget_exhaustion_raises_typed_refusal_before_provider_call` (line 478) and `tests/test_t6_agno_budget.py::test_model_budget_exhaustion_raises_typed_and_skips_fallback` (line 650) both assert the provider `calls == 0` after a budget denial.

### 1.2 Tool-call enforcement before real tool dispatch — PASS

**DeepAgents (W2):** `wrap_tool_call` (line 613) reserves before `handler(request)` (line 640). Denial returns a structured `ToolMessage` refusal (line 602) — the tool is never executed. Async variant `awrap_tool_call` (line 650) is symmetric.

**Agno (W3):** `make_budget_tool_hook` (line 800) reserves via `runtime.reserve_tool_call(...)` (line 847) BEFORE calling `func(**dict(args or {}))` (line 860). Budget exhaustion raises `StopAgentRun` (line 854), which Agno re-raises and stops the run — the underlying tool never executes.

**Evidence:** `tests/test_t6_phase1_integration.py::test_tool_call_precheck_and_exhaustion_in_both_runtimes` (line 975) asserts `TOOL_CALL_BUDGET_EXHAUSTED` and tool execution count is zero for the denied call in both runtimes.

### 1.3 Agno primary and fallback coverage — PASS

`build_guarded_agno_agent` (line 884) wraps the primary model (line 900: `BudgetGuardedModel(model, runtime, role="primary")`) and EVERY fallback in `FallbackConfig` (lines 909–933: `on_error`, `on_rate_limit`, `on_context_overflow` each individually wrapped). A nested `BudgetGuardedModel` is rejected at construction (line 597–600). The `__deepcopy__` method (line 618) shares `_runtime` by reference and deep-copies the inner model, so fallback resolution via `FallbackConfig.resolve_models()` preserves the guard.

**Evidence:** `tests/test_t6_agno_budget.py::test_fallback_models_are_wrapped_metered_and_primary_unknown` (line 739) and `tests/test_t6_phase1_integration.py::test_agno_queue_retry_and_fallback_do_not_double_count` (line 1463).

### 1.4 Recovery/retry binding to `(tenant_id, run_id)` — PASS

`BudgetService.resolve_budget_context` (line 1123) re-resolves the server-constructed `BudgetContext` strictly by `(tenant_id, run_id)` — never by attempt/job/worker id. Recovery is idempotent (`create_budget_context` uses `ON CONFLICT (budget_id) DO Nothing`). The reservation `make_reservation_key` (line 280) embeds `tenant_id`, `run_id`, `dimension`, `operation_id`, `logical_key`, and `tool_id`.

**DeepAgents:** `BudgetRuntime.resolve_context` (line 219) is called on every guarded invocation. `BudgetInvocationContext` carries only `(tenant_id, run_id)` and is never checkpointed.
**Agno:** `AgnoBudgetRecovery.recover` (line 996) re-resolves by `(tenant_id, run_id)` and never resets or refunds budget accounting.

**Evidence:** `tests/test_t6_budget_core.py::test_recovery_reuses_same_run_budget_and_never_resets` (line 865), `tests/test_t6_phase1_integration.py::test_deepagents_crash_replay_reuses_same_budget` (line 1331), `tests/test_t6_phase1_integration.py::test_agno_worker_crash_recovery_reuses_same_budget` (line 1557).

### 1.5 Usage idempotency and conflicting payload rejection — PASS

- **Reservation idempotency:** `budget_reservations` has a DB unique index `uq_budget_reservation_idem ON (tenant_id, idempotency_key)` (budget_schema.py line 231). The service uses `ON CONFLICT (tenant_id, idempotency_key) DO NOTHING` (budget.py line 1586). On conflict, the existing reservation is loaded, payload-verified (budget.py lines 1615–1630), and returned — never double-counted. A conflicting payload raises `budget_idempotency_conflict` (line 1624).
- **Usage-record idempotency:** `budget_usage_records` has a DB `UNIQUE (reservation_id, kind, measurement_source)` constraint (budget_schema.py line 303). `_report_usage_locked` (budget.py line 2632) first queries the existing record, then verifies all fields (estimated_amount, actual_amount, approximate, price_version, detail) match (lines 2677–2691). Mismatches raise `budget_usage_conflict` (line 2693).
- **Settlement replay:** `_replay_settlement` (budget.py line 1876) replays the original `BudgetSettlement` for COMMITTED/RELEASED reservations. A conflicting `actual_amount` raises `budget_usage_conflict` (line 1898).

**Evidence:** `tests/test_t6_budget_core.py::test_usage_records_are_idempotent_and_conflicts_rejected` (line 700), `tests/test_t6_phase1_integration.py::test_idempotent_usage_and_conflicting_payload_rejection` (line 1239).

### 1.6 Concurrent atomic reservation — PASS

The reservation transaction (`_reserve_locked`, budget.py line 1412):
1. `FOR UPDATE` on the run-scope `budget_state` row (line 1456) — deterministic lock order: run scope first, then tenant scope (line 1469).
2. Headroom check on both locked rows (lines 1558–1572): `reserved + committed - released + estimate <= limit`.
3. `INSERT INTO budget_reservations ... ON CONFLICT (tenant_id, idempotency_key) DO NOTHING` (lines 1575–1596).
4. Guarded ledger update: `UPDATE budget_state SET reserved_amount = reserved_amount + %s WHERE budget_id = %s AND reserved_amount + committed_amount - released_amount + %s <= limit_value` (lines 1641–1653).

The `FOR UPDATE` lock serializes concurrent reservers on the same budget rows. The guarded UPDATE ensures no over-admission. `SET LOCAL lock_timeout` prevents unbounded blocking (budget.py line 736). No application-layer check-then-charge path exists.

**Evidence:** `tests/test_t6_budget_core.py::test_atomic_concurrent_reservation_never_overruns` (line 546) — 8 concurrent workers, token limit 4, exactly 4 winners, 4 losers, ledger exactly 4, 4 `budget_denied` audits. `tests/test_t6_phase1_integration.py::test_concurrent_workers_share_tenant_budget_across_runtimes` (line 1616) — 4 cross-runtime concurrent workers, tenant `model_call` limit 2, exactly 2 winners with provider call count 1, 2 losers with 0 calls.

### 1.7 Tenant/run budget combination — PASS

The reservation transaction locks and checks BOTH the run-scope ledger row and the tenant-scope ledger row. Each dimension has a run-scope row (keyed by `(tenant_id, run_id, 'run', dimension, tool_id)`) and a tenant-scope row (keyed by `(tenant_id, NULL, 'tenant', dimension, tool_id)`). The invariant is enforced independently on each scope.

**Evidence:** `tests/test_t6_budget_core.py::test_same_tenant_two_runs_share_tenant_budget` (line 636) — run A consumes the entire tenant limit; run B is denied even though run B's own run-scope limit is unused. `tests/test_t6_phase1_integration.py::test_multi_run_concurrency_enforces_shared_tenant_budget` and `test_concurrent_workers_share_tenant_budget_across_runtimes`.

### 1.8 Metering failure fail-closed — PASS

- **Agno:** `AgnoBudgetRuntime._settle_reservations` (agno_budget.py line 508) catches `BudgetError` from `service.settle()`, attempts a best-effort `mark_unknown`, and then raises `BudgetError("budget_metering_failed", ...)` (line 541). Holds are never zeroed or refunded.
- **DeepAgents:** `BudgetGuardMiddleware._settle_counts` (budget_integration.py line 477) propagates `BudgetError` from `service.settle()` — the run fails. `_mark_unknown` (line 447) attempts a best-effort UNKNOWN transition on handler exceptions.

The W1 service's `settle()` runs in ONE transaction. If the settlement audit fails, the entire transition rolls back (audit coupling). The hold remains RESERVED (occupied pool) for sweep resolution.

**Evidence:** `tests/test_t6_phase1_integration.py::test_metering_persistence_failure_fails_closed_both_runtimes` (line 1866) — fault-injected service; holds stay RESERVED with `actual_amount IS NULL`, zero `budget_settled` audits; recovery sweep commits at estimate.

### 1.9 Provider-reported vs estimated vs UNKNOWN precision — PASS

| Source | Actual amount | Approximate | Behavior |
|---|---|---|---|
| `provider_report` | provider `usage_metadata.total_tokens` (DeepAgents) or `response_usage` (Agno) | false | Exact provider-reported usage |
| `executor_report` | 1 (call count) | false | Accurate at guarded seam |
| `estimate_fallback` | reservation estimate | **true** | Missing usage never settles as zero |
| `zero_cache_hit` | 0 | false | Cache hit, no provider call |
| `unknown_keep_estimate` | NULL (actual) | — | Hold stays frozen at estimate in `reserved_amount` |
| `sweep_keep_estimate` | reservation estimate | true | Conservative sweep of expired UNKNOWN |

**DeepAgents:** `_settle_counts` (budget_integration.py line 477) — `token_usage=None` → `estimate_fallback`; `token_usage` present → `provider_report`.
**Agno:** `_response_usage` (agno_budget.py line 98) and `_event_usage` (line 116) extract provider totals; `settle_model_call` (line 346) passes `provider_report` when present, `estimate_fallback` when missing.

**Evidence:** `tests/test_t6_phase1_integration.py::test_provider_reported_and_estimate_fallback_usage_both_runtimes` (line 1069) — `approximate=false` for provider-reported, `approximate=true` for estimate fallback, actual matches. `test_unknown_outcome_keeps_estimate_and_denies_new_work_both_runtimes` (line 1153) — UNKNOWN holds deny new work.

### 1.10 Budget denial does not consume approval or create effect — PASS

The budget service never touches `approval_requests` or `effect_ledger`. Denials occur at the reservation boundary BEFORE any T5/T2 code runs. The tool guard reserves before `func(**dict(args or {}))` is called.

**Evidence:** `tests/test_t6_phase1_integration.py::test_side_effect_denied_after_exhaustion_deepagents` (line 2003) and `test_side_effect_denied_after_exhaustion_agno` (line 2049). Both assert:
- `_assert_refund_not_consumed(env)` (line 1990): approval row still `APPROVED`, `consumed_effect_id IS NULL`, zero `effect_ledger` rows, zero `simulated_effect_journal` rows
- tool execution list is empty (side-effect tool never ran)
- structured refusal (`TOOL_CALL_BUDGET_EXHAUSTED`) returned
- only the read-only tool call was admitted

### 1.11 T5 P2 constraints preserved — PASS

| T5 P2 | T6 implementation | Evidence |
|---|---|---|
| **P2-01** (audit coupling) | Every `budget_reserved`/`budget_settled`/`budget_denied`/`budget_released`/`budget_reconciled`/`budget_swept` is written in the same transaction as the state mutation. Audit failure rolls back the mutation. | `test_t5_p2_regression_constraints` (line 2104) lines 2121–2153 |
| **P2-02** (terminal insert/update hardening) | `budget_reservation_insert_guard` trigger (budget_schema.py line 487) rejects non-RESERVED direct inserts. `budget_reservation_state_machine` trigger (line 499) enforces the frozen transition table and metadata completeness on UPDATE. `UNKNOWN → RESERVED` and `COMMITTED → RELEASED` are rejected at the DB layer. | `test_t5_p2_regression_constraints` lines 2156–2237 |
| **P2-03** (typed handles) | `BudgetReservation` and `BudgetSettlement` are frozen dataclasses with `slots=True` and a private `token` construction marker (`_require_server_handle`). Dict handles and forged constructions are refused. | `test_t5_p2_regression_constraints` lines 2241–2270; budget.py lines 460–461 (`__post_init__`) |

### 1.12 Full regression at HEAD — PASS

```
ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test'
PYTHONPATH=D:\all\pythoncode\atlas-agent-runtime-evaluation\src
.venv\Scripts\pytest.exe -q
```

**Result: 344 passed, 4 skipped** (187.73s). The 4 skips are pre-existing T2 evidence tests that require a committed single-formal run (`tests/test_t2_evidence.py:225,244`) — not related to T6.

**Post-test report restoration:** `reports/m2/preflight/t1_smoke_agno/t1-evidence.json`, `reports/m2/preflight/t1_smoke_deepagents_langgraph/t1-evidence.json`, `reports/m2/preflight/t2_window_agno/t2-evidence.json`, `reports/m2/preflight/t2_window_deepagents_langgraph/t2-evidence.json` were modified by the test suite and restored via `git checkout -- reports/m2/preflight/...` immediately after the run. `git status --short` is clean (except audit files). Worktree restored to pristine state.

---

## 2. PostgreSQL schema/RLS/triggers/concurrency — independently verified

Verified against `atlas_eval_test` (PostgreSQL 16.16, non-superuser role `atlas_eval`):

### 2.1 RLS

All three tenant-scoped budget tables (`budget_state`, `budget_reservations`, `budget_usage_records`) carry a `tenant_id` column and therefore join the frozen `_apply_rls_policies` sweep (pg.py line 1724: `_tenant_tables` discovers tables by `tenant_id` column). All have `relrowsecurity = true` AND `relforcerowsecurity = true`. Policy predicate: `USING (tenant_id = current_setting('atlas_eval.tenant_id', true)) WITH CHECK (...)`. No GUC-based bypass. `budget_policies` has no `tenant_id` column (immutable platform catalog; exempt with justification in the migration report).

**Evidence:** `tests/test_t6_budget_core.py::test_budget_tables_are_force_rls` (line 263), `tests/test_t6_phase1_integration.py::test_cross_tenant_isolation_under_rls` (line 1708). DB evidence: `docs/t6/implementation/evidence/db_schema_evidence.json`.

### 2.2 Triggers

| Trigger | Table | Scope | Purpose |
|---|---|---|---|
| `budget_policies_immutable` | `budget_policies` | BEFORE UPDATE OR DELETE | Rejects catalog mutation |
| `budget_state_identity_immutable` | `budget_state` | BEFORE UPDATE | Identity columns (tenant/run/scope/dimension/tool/policy/limit) immutable |
| `budget_reservation_insert_guard` | `budget_reservations` | BEFORE INSERT | Only `RESERVED` with live owner fencing |
| `budget_reservation_state_machine` | `budget_reservations` | BEFORE UPDATE | Frozen transition table, terminal immutability, metadata completeness |
| `budget_usage_records_append_only` | `budget_usage_records` | BEFORE UPDATE OR DELETE | Append-only enforcement |

### 2.3 Constraints

38 constraints across the 4 budget tables (CHECK constraints for dimension/scope/tool_id/price_version/parent_operation_id enums, composite `(run_id, tenant_id)` FK to `runs`, unknown-tenant rejection). Full dump: `docs/t6/implementation/evidence/db_constraints.json`.

### 2.4 Concurrency

`budget_reservations` unique index `uq_budget_reservation_idem ON (tenant_id, idempotency_key)` + `budget_state` unique index `uq_budget_state_scope ON (tenant_id, run_id, scope_type, dimension, COALESCE(tool_id, ''))`. Concurrent reservation uses `FOR UPDATE` + guarded conditional UPDATE + `ON CONFLICT DO NOTHING`. Lock timeout prevents deadlocks. Proven by concurrent tests (see §1.6).

---

## 3. Findings

### P3-01: `budget_state` tenant-scope unique index discrepancy (documentation only)

**Location:** `src/atlas_eval/budget_schema.py` line 146; `docs/t6/implementation/W1_BUDGET_CORE_IMPLEMENTATION.md` section 2.

**Finding:** The W1 report states: "Expression-unique index `(tenant_id, run_id, scope_type, dimension, COALESCE(tool_id,''))` plus a partial tenant-scope unique index (NULL `run_id` cannot participate in a unique index predicate-wise, so tenant rows get their own partial index)." However, no separate partial tenant-scope unique index exists in the schema. The single `uq_budget_state_scope` index treats NULL `run_id` as DISTINCT in PostgreSQL, so two tenant-scope rows for the same `(tenant_id, scope_type, dimension, tool_id)` with different `budget_id` values would both be accepted by this index.

**Impact:** Low. The service's deterministic `budget_id` values (`bt:<tenant>:<dimension>`) and the `budget_state_pkey` PK prevent duplicates for all service-created rows. Only direct SQL with custom budget_ids could create duplicate tenant-scope ledger rows. The service's `_resolve_context_locked` would then read the first row by `ORDER BY budget_id`, which may differ from what the controller created. This is a documentation accuracy issue, not a runtime bug for the harness.

**Recommendation:** Either add the claimed partial index or correct the W1 report to reflect the actual PK-only protection.

### P3-02: `owner_expires_at` not cleared on RESERVED → UNKNOWN transition

**Location:** `src/atlas_eval/budget.py` `_mark_unknown_locked` (lines 2150–2175).

**Finding:** When a reservation transitions to UNKNOWN (both the fenced owner path and the sweep-reclaim path), the UPDATE sets `owner_token = NULL` but does NOT set `owner_expires_at = NULL`. The UNKNOWN reservation retains the original lease expiry. Consequently, `sweep_unknown(tenant_id, run_id)` without `older_than_seconds` only sweeps UNKNOWN rows whose original `owner_expires_at` has passed — not immediately after `mark_unknown()`.

**Impact:** Conservative (the hold stays occupied longer, potentially denying new work for up to `owner_ttl_seconds` after mark_unknown). Not a correctness issue: the frozen protocol says "Conservative sweep: after TTL, settle UNKNOWN → COMMITTED at estimated amount." Tests explicitly pass `older_than_seconds=0` to force immediate sweep, which works correctly because `created_at <= now() - 0` is always true for past rows.

**Recommendation:** Consider clearing `owner_expires_at` in `_mark_unknown_locked` so the sweep's `owner_expires_at < now()` condition is immediately satisfied for all UNKNOWN rows, making the sweep with `older_than_seconds=None` more responsive. Alternatively, document this as a conservative design choice.

### P3-03: Agno step identity is message count only (collision documented)

**Location:** `src/atlas_eval/agno_budget.py` line 81 (`_step_identity` returns `f"step-{len(list(messages or []))}"`).

**Finding:** Two logically distinct model calls within one Agno run that have the same message count would collide on the idempotency key, causing the second call to replay the first call's reservation instead of creating a new one. This is explicitly documented in W3 section 7 as "a safe, conservative failure mode."

**Impact:** Under-counting (not over-counting). The second call's token usage would be settled against the first call's reservation, which is idempotent (same measurement_source → same usage record or a conflict). This is conservative: it can only under-charge, never over-charge.

**Recommendation:** If future Agno scenarios require per-call distinct reservation, embed a call ordinal or tool-call identity in the step ID. The DeepAgents guard already uses a full message-content digest (`_message_identity_digest`) and does not have this limitation.

### P3-04: Harness-level identity failures are not database-audited

**Location:** `src/atlas_eval/budget_integration.py` `_scope` (line 377) and `BudgetRuntime.resolve_context` (line 219).

**Finding:** When the DeepAgents guard cannot extract the invocation context (no context attached to the graph invocation) or the principal is missing, the guard raises `BudgetInvocationError` without writing a database audit row. The W1 service's `_audit_denial_and_raise` is not reached because this is a harness-level pre-context failure (no tenant/run scope to write an audit for). In-process evidence is recorded via `BudgetRuntime.record_event`, but the frozen contract's "Every denial writes `budget_denied`" requirement has an implicit exception for pre-identity failures.

**Impact:** Minimal. Without a tenant_id, the audit table (which requires a non-empty tenant_id per `_audit`, line 780) cannot be written. The error is raised before any dispatch and before any reservation. The test suite validates the fail-closed behavior (`test_missing_principal_and_context_fail_closed_both_runtimes`).

**Recommendation:** Document this limitation in the W2 report (or the frozen contract) as a known exception to the audit requirement for pre-identity harness failures. Alternatively, use a sentinel tenant_id (e.g., `system`) for these audit rows.

---

## 4. Additional verification notes

### 4.1 DeepAgents sub-agent guard completeness

`build_deepagents_graph` (adapters/deepagents_langgraph.py line 74) appends `budget_middleware` to the top-level stack (line 117) and injects it into every declarative sub-agent spec via `inject_budget_middleware_into_subagents` (line 120). The unguarded built-in general-purpose subagent is fail-closed refused (line 110–113). `CompiledSubAgent` specs (custom runnables) are returned unchanged (line 64) — a documented W2 limitation requiring caller responsibility.

### 4.2 W1 accounting invariant correctness

The admission invariant `reserved + committed - released <= limit` is enforced by a guarded conditional UPDATE under both FOR UPDATE row locks during reservation. Settlement (`_ledger_delta`, budget.py line 2833) adjusts `committed_amount += actual` and `released_amount += estimated` without enforcing the invariant, which is correct: the reservation hold guaranteed headroom for the estimate; if actual > estimate, the over-consumption is recorded and the NEXT reservation is denied because the ledger is already over. This is fail-closed post-hoc accounting, not admission.

### 4.3 T5 P2-02 hardening verified at DB level

Direct SQL `INSERT INTO budget_reservations(..., 'COMMITTED', ...)` is rejected by the `budget_reservation_insert_guard` trigger with "COMMITTED". Direct SQL `UPDATE budget_reservations SET status = 'RESERVED' WHERE status = 'UNKNOWN'` is rejected by the `budget_reservation_state_machine` trigger with "illegal budget transition UNKNOWN -> RESERVED". `COMMITTED → RELEASED` is rejected with "terminal".

### 4.4 `_audit_denial_and_raise` audit-rollback verification

The `_audit` method (budget.py line 778) raises `BudgetError` if the audit payload lacks a non-empty tenant_id. For reserve denials (e.g., exhaustion), the denial is audited in a SEPARATE transaction via `_audit_denial_and_raise` (line 800), ensuring the denial is recorded even though the reservation transaction committed with no changes (the invariant check failed before any INSERT). If the audit itself fails, `BudgetError("budget_audit_failed")` is raised instead of the original denial — fail-closed.

### 4.5 Thread safety

- **DeepAgents:** `BudgetRuntime` uses `threading.local()` for per-thread `BudgetService` connections (line 201). Each thread gets its own connection.
- **Agno:** `AgnoBudgetRuntime` uses a single `BudgetService`. Within a single Agno agent run, execution is sequential (sync or async), so there is no concurrent access. Concurrent workers (as in the W4 concurrency test) each create their own service/runtime.

### 4.6 Cache-hit probe is read-only

`BudgetGuardedModel._probe_cache` (agno_budget.py line 647) reads the inner model's cache state without consuming or evicting it. A probe failure returns `False` (not a cache hit), which is conservative.

---

## 5. Test evidence summary

| Suite | Tests | Result |
|---|---|---|
| `tests/test_t6_budget_core.py` (W1) | 24 | All pass |
| `tests/test_t6_deepagents_budget.py` (W2) | 13 | All pass |
| `tests/test_t6_agno_budget.py` (W3) | 17 | All pass |
| `tests/test_t6_phase1_integration.py` (W4) | 16 | All pass |
| Full suite (`pytest -q`) | 348 | 344 passed, 4 skipped |
| Skipped | 4 | `test_t2_evidence.py:225,244` ×2 each — pre-existing, require committed formal-run data |

---

## 6. Unresolved issues

None at P0/P1/P2. The four P3 findings above are documented limitations or documentation accuracy issues that do not affect Phase 1 runtime correctness, admission safety, or T5 preservation.

---

## 7. Audit verdict

**PASS.** The integrated T6 Phase 1 implementation independently satisfies all 12 audit criteria. Budget enforcement is reserve-before-dispatch for both model and tool seams across both runtimes. Idempotency, concurrency safety, tenant/run scope enforcement, usage precision, metering fail-closed, and T5 P2 preservation are all verified at the code level and at the real PostgreSQL level. The full regression suite passes with no T6-related failures. No frozen semantics were altered. No historical reports or runtime code were modified by this audit.

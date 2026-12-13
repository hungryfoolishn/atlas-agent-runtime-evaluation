# T6FP-W1 Budget Core — Independent Audit Report

- **Audit ID:** T6FP-W1 (Formal Preflight W1 — Budget Core / PostgreSQL, independent auditor)
- **Date:** 2026-12-14
- **Worktree:** `C:\Users\admin\.codex\worktrees\t6fp-w1\atlas-agent-runtime-evaluation`
- **Branch:** `codex/t6-formal-preflight-w1-budget-audit` (base `b486826`)
- **Scope audited (source read in full, not from Phase 1 reports):**
  `src/atlas_eval/budget_schema.py`, `src/atlas_eval/budget.py`, migration/RLS wiring in `src/atlas_eval/pg.py`, `tests/test_t6_budget_core.py`, `tests/test_t6_phase1_integration.py`.
- **Runtime code modified:** none. Only audit deliverables plus one audit-only probe test (`tests/audit_t6_w1_budget_probes.py`, sanctioned by the audit brief) were added.
- **Evidence:** `docs/t6/formal-preflight/evidence/T6FP-W1_evidence.json`, `docs/t6/formal-preflight/evidence/T6FP-W1_pytest_output.txt`.

## 1. Test commands and results (real PostgreSQL)

DSN: `ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test'`, `PYTHONPATH=<worktree>\src`, pytest from `D:\all\pythoncode\atlas-agent-runtime-evaluation\.venv\Scripts\pytest.exe`.

| Command | Result |
| --- | --- |
| `pytest.exe tests/test_t6_budget_core.py -v --tb=short` | **24 passed** in 4.22s |
| `pytest.exe tests/test_t6_phase1_integration.py -v --tb=short` | **16 passed** in 8.49s |
| `pytest.exe tests/audit_t6_w1_budget_probes.py -v --tb=short` (audit-only probes, see §4) | **5 passed** |
| Combined rerun for the record (output saved to evidence) | **45 passed** in 11.52s |

All state-machine/concurrency conclusions below are based on real-PostgreSQL evidence plus direct source reading. No formal batches and no full regression were run.

## 2. Verified controls (independently confirmed)

| Control | Verdict | Evidence (file:line) / test |
| --- | --- | --- |
| State-machine transitions + terminal immutability | **Verified** | DB-level trigger: `budget_schema.py:411-505` (RESERVED→{RESERVED,COMMITTED,RELEASED,UNKNOWN}; UNKNOWN→{UNKNOWN,COMMITTED,RELEASED}; COMMITTED/RELEASED terminal, binding columns immutable); direct-SQL illegal transitions rejected by `test_t6_budget_core.py:301` and `tests/audit_t6_w1_budget_probes.py` (service paths) |
| Reservation lifecycle (reserve → settle / release / mark-unknown) | **Verified** | `budget.py:1270-1682` (reserve), `1685-1874` (settle), `1921-2045` (release), `2047-2211` (mark_unknown); ledger accounting test `test_t6_budget_core.py:420` |
| Atomic concurrency + invariant updates | **Verified for amount invariants** | deterministic lock order run→tenant (`budget.py:1455-1481` `FOR UPDATE`), admission invariant checked under both row locks (`budget.py:1558-1572`), guarded conditional ledger update (`budget.py:1641-1663`); concurrent overrun test `test_t6_budget_core.py:546` (24/24 and integration 16/16 pass). See finding T6FP-W1-001 for the counter-based (concurrency) gap |
| Lock ordering | **Verified** | reserve: run row → tenant row (`budget.py:1456-1474`); all settlement deltas iterate run→tenant (`budget.py:2850`); reservation row is locked first in every settlement path (`budget.py:1743-1747`, `1966-1970`, `2089-2093`, `2279-2283`) — no inverted order found |
| Usage idempotency + conflicting-payload rejection | **Verified** | `(reservation_id, kind, measurement_source)` uniqueness (`budget_schema.py:303`), replay/conflict comparison (`budget.py:2669-2700`), settlement replay conflict check (`budget.py:1876-1919`); tests `test_t6_budget_core.py:700`, `test_t6_phase1_integration.py:1239` |
| UNKNOWN reconciliation / no zero clearing | **Verified** | UNKNOWN settle refused (`budget.py:1752-1759`), verifier-gated reconcile only (`budget.py:2214-2424`, no UNKNOWN→RESERVED path), conservative sweep commits at estimate (`budget.py:2426-2534`), `zero_cache_hit` is the only intentional zero and applies only to RESERVED settlement (`budget.py:1800-1802`); tests `test_t6_budget_core.py:758-864` |
| Retry/recovery keyed by `(tenant_id, run_id)`, never resets budget | **Verified** | `resolve_budget_context` keys strictly on tenant+run and fails closed (`budget.py:1123-1150`, `_resolve_context_locked` re-reads ledger rows, `1171-1267`); canonical idempotency key embeds tenant/run (`budget.py:280-306`); retry gating `budget.py:1520-1557`; tests `test_t6_budget_core.py:865,895`, `test_t6_phase1_integration.py:1331,1463,1557` |
| Tenant isolation (DB RLS / service / runtime) | **Verified** | migration wires budget tables before RLS re-apply (`pg.py:447-452`), ENABLE+policy+FORCE for every tenant table (`pg.py:1709-1775`), deny-all when GUC unset (`pg.py:1510-1513`); service sets tenant-scoped GUC per transaction (`budget.py:726-776`) and scopes lookups (`budget.py:2721-2761`); probes confirm no-GUC connections see 0 budget rows and cross-tenant service reads return None; tests `test_t6_budget_core.py:263,966`, `test_t6_phase1_integration.py:1708` |
| Audit coupling + rollback behavior | **Verified** | same-transaction audit writes (`budget.py:778-798`); denial audits committed in their own transaction after the admission txn rolls back (`budget.py:800-827`); audit failure fails closed; metering-failure rollback test `test_t6_budget_core.py:729`, `test_t6_phase1_integration.py:1866` |
| Migration wiring | **Verified** | `apply_budget_schema` ordered before `_apply_rls_policies` inside one transactional migration (`pg.py:434-456`); idempotent guarded DDL; composite `(run_id, tenant_id)` FKs (`budget_schema.py:526-549`); unknown-tenant rejection checks on all budget tables (`budget_schema.py:176-181,267-272,314-319`) |

## 3. Findings

### T6FP-W1-001 — Cross-dimension concurrency-limit TOCTOU (admission overrun)
- **Severity:** P2
- **Blocking:** Non-blocking for ledger amount invariants (they hold; see §2). Recommended to fix before any formal W-phase experiment that makes concurrency-limit claims.
- **Evidence:** `src/atlas_eval/budget.py:1483-1519` — run- and tenant-scope concurrency admission uses `SELECT count(*)` over `budget_reservations` *without* locking the `concurrency` `budget_state` rows; the row locks taken (`budget.py:1456-1474`) belong to the *reserving dimension* (e.g. `token`), so reservations of different dimensions never serialize against each other. Probe reproduction: `tests/audit_t6_w1_budget_probes.py::test_probe_cross_dimension_concurrency_count_race` (barrier-synchronized `token` + `tool_call` reservations, run-scope concurrency limit 1 → both admitted, 2 live rows; evidence JSON §probe_observations).
- **Impact:** The frozen concurrency cap can be transiently exceeded whenever work of different dimensions is admitted concurrently (up to N_dimensions extra live holds). Does not corrupt `budget_state` amount invariants and the holds are eventually settled/released, but admission-control guarantees stated for concurrency are not atomic.
- **Recommendation:** `SELECT ... FOR UPDATE` the run- and tenant-scope `concurrency` ledger rows (in the frozen run→tenant order) before the count checks, or enforce the cap with the same guarded conditional-update pattern used for amounts.

### T6FP-W1-002 — `per_tool_call` policies: only one tool per policy version is publishable
- **Severity:** P2
- **Blocking:** Non-blocking for the W1 core lifecycle; blocks any Phase 1 use of per-tool budgets for more than one tool under a single policy version (W1 currently tests exactly one tool). Requires a frozen-contract amendment.
- **Evidence:** `src/atlas_eval/budget_schema.py:87` — `PRIMARY KEY (policy_id, policy_version, dimension, scope)` excludes `tool_id`, while `uq_budget_policy_tool` (`budget_schema.py:94-100`) suggests multi-tool support. `ensure_policies` (`budget.py:849-906`) inserts with `ON CONFLICT (policy_id, policy_version, dimension, scope) DO NOTHING`; a second tool therefore collides on the PK, is skipped, and the post-insert verification raises `budget_policy_conflict`. Probe: `tests/audit_t6_w1_budget_probes.py::test_probe_per_tool_call_second_tool_policy_conflict`. The frozen doc `docs/t6/T6_BUDGET_DATABASE_SCHEMA.md:33` carries the same PK — the implementation faithfully reproduces a frozen-design inconsistency.
- **Impact:** A policy version can express at most one `per_tool_call` limit; publishing a second tool fails with `budget_policy_conflict` even though values are not actually conflicting. Callers must publish separate `policy_id`s as a workaround, which fragments the policy catalog.
- **Recommendation:** Amend the frozen schema so tool-scoped policies are keyed including `tool_id` (e.g. PK `(policy_id, policy_version, dimension, scope, COALESCE(tool_id,''))` via expression index + drop the plain PK for `per_tool_call`), or document the one-tool-per-version restriction explicitly in the frozen contract.

### T6FP-W1-003 — Settlement/reconciliation ledger deltas are unguarded (ledger can exceed `limit_value` silently)
- **Severity:** P3
- **Blocking:** Non-blocking (fail-closed for future admission; consumption overrun is inherently post-hoc), but the `_ledger_delta` docstring (`budget.py:2842-2849`) overstates the invariant, and there is no DB-level constraint or overage audit.
- **Evidence:** `src/atlas_eval/budget.py:2833-2867` — settlement deltas apply `committed_amount += actual; released_amount += estimated` with no guarded predicate (unlike the guarded reserve update at `budget.py:1643-1663`), and `budget_state` has no CHECK/trigger enforcing `reserved + committed - released <= limit` (`budget_schema.py:113-140`). Probe: `tests/audit_t6_w1_budget_probes.py::test_probe_settlement_above_estimate_pushes_ledger_over_limit` — settle(actual=100) and reconcile(confirmed_consumed, actual=200) on estimated=1 leave used=100/200 against limit=10 with no error and no overage audit row; the next reserve is denied.
- **Impact:** The frozen admission invariant is only an admission-time guard; actual usage above estimate silently drives the ledger past `limit_value`. Subsequent admission remains fail-closed, so this is an accounting/observability gap rather than an authorization bypass.
- **Recommendation:** Either (a) add a DB trigger constraining the post-delta invariant with an explicit, audited overage allowance, or (b) emit a dedicated `budget_overage` audit row and correct the `_ledger_delta` docstring so the invariant's admission-only scope is documented.

### T6FP-W1-004 — Idempotent reservation replay hands the original owner fence to the replaying caller
- **Severity:** P3 (informational; accepted idempotency semantics, trust boundary worth documenting)
- **Blocking:** Non-blocking.
- **Evidence:** `src/atlas_eval/budget.py:1598-1640` — a replay with the same canonical key but a different `owner_token`/`principal_id` returns the original reservation object (including `owner_token`, `claim_epoch`); the fence is validated against the handle, not the caller (`budget.py:1760-1783`). Probe: `tests/audit_t6_w1_budget_probes.py::test_probe_idempotent_replay_not_owner_fenced` — a different owner replayed the key and then settled the hold successfully.
- **Impact:** Any service-level caller able to invoke `reserve` with the same idempotency key obtains a fully usable settlement/release handle. This is consistent with crash-recovery replay semantics and the W1 test expectations, but it means the fence protects against stale handles, not against caller identity; the trust boundary is the `BudgetService` invocation layer.
- **Recommendation:** Document that idempotent replay returns the original fenced handle (caller identity is not re-verified), or return a read-only projection for replays from a different `owner_token`/`principal_id`.

## 4. Audit-only probe suite

`tests/audit_t6_w1_budget_probes.py` (committed as audit evidence; not part of the formal matrix) asserts the observed behavior for the RLS deny-all default, the T6FP-W1-002 conflict, the T6FP-W1-001 race, the T6FP-W1-003 ledger overrun, and the T6FP-W1-004 replay semantics. All 5 probes pass against real PostgreSQL.

## 5. Overall verdict

The W1 budget core is **sound for Phase 1 admission accounting**: the frozen state machine is enforced at the database layer, terminal rows are immutable, settlement/release/UNKNOWN transitions are fenced and idempotent, recovery is keyed by `(tenant_id, run_id)` without budget resets, usage evidence is append-only and conflict-checked, denials are audited fail-closed, and tenant isolation is enforced by FORCE RLS plus service-level scoping (probe-verified deny-all default).

Four findings are recorded (2×P2, 2×P3). None blocks the W1 core gate on its own; **T6FP-W1-001 and T6FP-W1-002 should be resolved (or explicitly waived with rationale in the formal-preflight gate) before any formal experiment or gate claim that relies on concurrency caps or multi-tool `per_tool_call` policies.**

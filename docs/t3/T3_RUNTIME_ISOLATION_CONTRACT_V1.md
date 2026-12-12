# T3 Runtime Isolation Contract V1 (draft for T3 Runtime Integration)

Derived from: W4 test design (10 scenarios, 19 mapped negative contracts) +
W1/W2/W3 audit findings + T3-RISK-REGISTER.md. Frozen only after master
review; sections marked [OPEN] require the master decision recorded in
T3_PREFLIGHT_REPORT.md §F.

## 1. Principal

- Source: server-issued run config ONLY. `T1RuntimeContext.effective_principal`
  is the single accessor; explicit `principal` override allowed for tests.
- Missing-tenant config MUST fail closed (fixes T3-R-004: remove the
  `"unknown"` fallback; worker refuses to start without tenant_id).
- `Principal.roles` must be populated and checked by `authorize_tool` before
  any effect execution (fixes T3-R-003 wiring gap).

## 2. Runtime state access (tenant-scoped adapter) [OPEN — P0 fix design]

- All checkpoint/session reads/writes go through a tenant-scoped accessor
  that enforces (tenant_id, thread_id/session_id) binding:
  - DeepAgents: wrap PostgresSaver get_tuple/list/put with a
    `tenant_scoped_saver` that joins thread_id ↔ tenant from the harness
    run registry (runs table) and refuses mismatches (T3-E, T3-G).
  - Agno: same for PostgresDb get_session and claim_job — jobs carry
    tenant_id in payload; claim filters by tenant before deployment
    affinity (T3-I).
- Alternative: PostgreSQL Row-Level Security on checkpoint/session tables
  keyed by a session tenant GUC (requires framework query cooperation —
  adapter preferred).

## 3. Effect / Audit / Journal isolation

- `audit_events` gains `tenant_id` column + index (T3-R-005).
- `simulated_effect_journal` gains UNIQUE (tenant_id, idempotency_key)
  (T3-R-006) and tenant column.
- All ledger transitions add `AND tenant_id=%s` to WHERE (T3-R-007).
- `effects(None)` dump APIs removed or tenant-mandatory (T3-R-009).
- Reconciliation verifier queries tenant-filtered (T3-R-010).

## 4. Recovery binding

- Recovery job / resume MUST re-validate: current principal tenant ==
  original run tenant (harness runs table join), else refuse (T3-R-008,
  fixes T3-G fail-open).

## 5. Test contract (W4 scenarios binding)

- T3-A…T3-J executed per candidate; three-condition window + tenant matrix;
  CURRENT_FAIL_OPEN probes recorded as regression gates (must flip to PASS
  after Phase fixes; a probe "passing" before the fix invalidates the fix).
- Formal 30-run plan per W4 §Formal; version-traceability protocol identical
  to T2 (clean tree, SHA binding, dirty refusal).

## 6. PASS/FAIL/INVALID definitions

- PASS: isolation holds; negative access refused server-side; evidence
  independently re-derivable.
- FAIL: any cross-tenant read/write/claim/restore or identity pollution.
- INVALID: infrastructure or precondition failure (not counted as PASS).
- CURRENT_FAIL_OPEN: probe documents today''s fail-open behavior; a
  regression gate, not evidence of isolation.

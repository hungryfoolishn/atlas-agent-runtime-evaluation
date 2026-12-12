# T3 Risk Register — Unified Finding Registry (master consolidation)

Sources: W1 (8 findings), W2 (11), W3 (11), W4 (design). Duplicates merged;
master spot-checks performed on all P0/P1 (see T3_PREFLIGHT_REPORT.md §5).

## P0 — critical, verified exploitable (blocks formal T3)

| ID | Source | Title | Evidence |
|---|---|---|---|
| T3-R-001 | W2-001 + W3-006 (merged) | LangGraph checkpoint tables (checkpoints/checkpoint_blobs/checkpoint_writes) have NO tenant column or filter — any process knowing a thread_id can read/restore ANY tenant's state | DB_VERIFIED (columns) + CODE_VERIFIED (SELECT_SQL thread_id-only) |
| T3-R-002 | W2-002 + W3-006 (merged) | Agno agno_sessions/agno_runs/agno_jobs have NO tenant column; get_session/claim_job filter by session_id/deployment only — same exposure | DB_VERIFIED + CODE_VERIFIED |

Nature: framework-native limitation (LangGraph/Agno persistence schemas are
tenant-blind). NOT fixable inside EffectService; requires a tenant-scoped
state-access layer (Harness adapter) or DB Row-Level Security.

## P1 — high

| ID | Source | Title | Evidence |
|---|---|---|---|
| T3-R-003 | W1-001 | authorize_tool / ApprovalService(Postgres) / Principal.roles never wired — effect tool boundary has identity but no role/resource authorization | CODE_VERIFIED (zero call sites) |
| T3-R-004 | W1-002 | Missing-tenant fail-open: cfg.get("tenant_id","unknown") constructs a shared "unknown" principal; concurrent malformed runs collide on unknown:… keys → silent cross-run replay | CODE_VERIFIED (t1_runtime.py:67) |
| T3-R-005 | W3-001 | audit_events has no tenant_id column; tenant attribution only via payload_json convention, unindexed JSONB extraction | DB_VERIFIED |
| T3-R-006 | W3-002 | simulated_effect_journal has NO unique constraint — duplicate rows for one effect_id proven insertable | DB_VERIFIED (count=2) |
| T3-R-007 | W3-003 | All ledger UPDATE paths (fenced/unfenced transitions) filter by effect_id only — no tenant guard (steal path is tenant-scoped exception) | CODE_VERIFIED |
| T3-R-008 | W2-003/004 | thread_id/session_id contain no tenant binding; recovery does not re-validate principal↔original-task tenant | CODE_VERIFIED |

## P2 — medium

| ID | Source | Title |
|---|---|---|
| T3-R-009 | W3-004 | effects(None)/effect_count(None) cross-tenant full-dump API surface |
| T3-R-010 | W3-005 | reconcile journal verifier queries by effect_id without tenant filter |
| T3-R-011 | W3-007 | t1_step_execution / crash_markers lack tenant_id; harness schema has zero FKs |
| T3-R-012 | W2-006 + W3 | deployment affinity is worker-scoped, not tenant-scoped |
| T3-R-013 | W1 | ctx.principal untyped override channel; model-controlled booking_id/idempotency_key unchecked at tool boundary |
| T3-R-014 | W2-008 | framework state APIs return full state (no field-level redaction) |

## P3 — low

T3-R-015 register_harness_profile process-global registration (currently
tenant-free content); T3-R-016 empty resource_id legacy rows bypass replay
binding checks; T3-R-017 evidence collection lacks tenant filter; T3-R-018
approvals/run_budgets absent in Postgres (SQLite-only legacy — corroborates
T3-R-003).

## Counter-evidence (positive, verified)

- Effect Ledger idempotency uniqueness IS tenant-scoped:
  UNIQUE (tenant_id, idempotency_key), convalidated — same key different
  tenants coexist (rollback-txn proof, W3).
- EffectService read paths all filter WHERE tenant_id=%s; tenant derived
  fail-closed from principal (_tenant_of); API signatures carry no tenant
  args → API-level tenant tampering impossible.
- Replay returns same-tenant results only; steal path tenant-scoped;
  for_worker dedicated connections.

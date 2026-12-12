# T3 Preflight — W3: Database / Effect Ledger / Idempotency / Audit Isolation Audit

Status: **COMPLETE** (read-only audit; zero schema/runtime changes)
Audit baseline SHA: `71a0296` (branch `codex/t3-preflight-w3-data`)
Live DB: PostgreSQL 16.16, `ATLAS_EVAL_PG_DSN=postgresql://…@localhost:5432/atlas_eval_test`
Evidence levels: CODE_VERIFIED / TEST_VERIFIED / DB_VERIFIED (all SQL run in
rollback-only transactions against the live DB; **zero rows persisted**).

Core audit question: **even with Agent State fully isolated, can the database
layer still allow cross-tenant read/write, idempotency conflicts, or audit
leaks?**

---

## 1. Audit scope + files examined

| File | Evidence focus |
|---|---|
| `src/atlas_eval/pg.py` | 44–201 `ensure_harness_schema`: runs(44-55), crash_markers(56-67), effect_ledger(69-84), V1 migration ALTER (87-94) + resource backfill (96-101), journal (99-112), status CHECK DO-blocks (123-150), t1_events(155-171), t1_step_execution(174-190), audit_events(192-199) |
| `src/atlas_eval/effects/service.py` | 249-269 `__init__` (exclusive conn + lock_timeout), 275-300+ `for_worker` factory, 270-367 `execute_effect`, 446-520 `reconcile`, 572-591 `lookup`, 598-618 `_claim_fresh`, 807-828 `_assert_binding`, 837-845 `_resolve_key`, 847-852 `_validate_ids`, 854-858 `_tenant_of`, 881-886 `_guard_exclusive_connection`, 888-917 `_settle`/`_audit`, 919-937 `_run_phase` |
| `src/atlas_eval/effect_ledger.py` | 46-118 legacy `commit`, 120-129 `lookup_by_operation`, 131-135 `lookup_by_key`, 134-167 `effects`/`effect_count` (optional tenant), 168-176 `find_full`, 178-211 `insert_pending`, 213-239 `try_steal_expired`, 241-267 `fenced_transition`, 269-309 `unfenced_transition`, 311-327 `insert_audit`/`audit_events`, 329-369 journal write/find, 387-398 `_find`, 441-447 `_assert_compatible` |
| `src/atlas_eval/t2_controller.py` | 397-441 `_fetch_effect_evidence` (direct SQL `WHERE tenant_id=%s`) |
| `src/atlas_eval/security.py` + `store.py` | approval/budget primitives — SQLite-only (`?` placeholders, store.py:18-47 DDL) |
| `docs/t3/preflight/W1_PRINCIPAL_CONTEXT_AUDIT.md`, `W2_RUNTIME_STATE_ISOLATION_AUDIT.md` | cross-references (T3-W1-001/002/003, T3-W2-001/002/003) |

## 2. Core call chains traced

1. **Effect write**: tool → `EffectService.execute_effect` (service.py:270) →
   `_tenant_of(principal)` (854, fail-closed) → `_resolve_key` (837) →
   `ledger.find_full(tenant, key)` (168) → `_claim_fresh` → `insert_pending`
   (ledger.py:178, `ON CONFLICT (tenant_id, idempotency_key) DO NOTHING` :203)
   → executor → `fenced_transition` (241, `WHERE effect_id AND status AND
   owner_token AND claim_epoch` :259-260).
2. **Replay**: `find_full(tenant, key)` → binding check `_assert_binding`
   (807) → original row result returned (330-335) — row is tenant-scoped by
   the find, so **no cross-tenant replay leak** exists in the service path.
3. **Reconcile**: `find_full(tenant, key)` (459) → `SimulatedJournalVerifier`
   → `find_simulated_effect(effect_id)` (ledger.py:363-369, **no tenant
   filter**) → `unfenced_transition(effect_id, …)` (269).
4. **Read/audit paths**: `lookup` (583, tenant-scoped find_full);
   `lookup_by_operation` (120-125, tenant+operation); `effects(tenant_id=None)`
   (134-150, **cross-tenant dump when None**); `audit_events(tenant_id)`
   (319-323, JSONB payload extraction, no column/index).

## 3. Findings

### Summary table

| ID | Severity | Evidence | Title |
|---|---|---|---|
| T3-W3-001 | P1 | DB_VERIFIED + CODE_VERIFIED | `audit_events` has no tenant_id column; audit attribution is payload-convention only |
| T3-W3-002 | P1 | DB_VERIFIED | `simulated_effect_journal` has no uniqueness at all — duplicate effects accepted at DB layer |
| T3-W3-003 | P1 | CODE_VERIFIED (+DB schema) | All ledger UPDATE paths filter by `effect_id` only — no tenant in any transition WHERE clause |
| T3-W3-004 | P2 | CODE_VERIFIED | `EffectLedger.effects(None)` / `effect_count(None)` are cross-tenant dump APIs |
| T3-W3-005 | P2 | CODE_VERIFIED | Reconciliation verifier reads journal by `effect_id` only (no tenant filter) |
| T3-W3-006 | P0 (cross-ref W2) | DB_VERIFIED | Framework-owned tables have NO tenant scoping at DB level (Agno sessions/jobs/runs; LangGraph checkpoints live inside `atlas_eval` schema) |
| T3-W3-007 | P2 | DB_VERIFIED + CODE_VERIFIED | `t1_step_execution` / `crash_markers` lack tenant_id; harness schema has ZERO foreign keys → orphan/unattributable rows possible |
| T3-W3-008 | P2 | CODE_VERIFIED | `_resolve_key` accepts caller idempotency_key verbatim — key governance is convention-only |
| T3-W3-009 | P2 | CODE_VERIFIED + DB_VERIFIED | Legacy blank `resource_id` rows bypass the replay binding check |
| T3-W3-010 | P3 | DB_VERIFIED | approvals/run_budgets are absent from Postgres (legacy SQLite-only) — unwired protections |
| T3-W3-011 | P3 | DB_VERIFIED | No index on `effect_ledger.run_id` / `operation_id`; no FK to `runs` — audit queries scan, orphans possible |

**Counts: 11 findings — P0 ×1 (cross-reference, master unifies with
T3-W2-001/002), P1 ×3, P2 ×5, P3 ×2.**

### Finding details

#### T3-W3-001 (P1) — `audit_events` has no tenant_id column

- **Evidence (DB_VERIFIED)**: `information_schema.columns` →
  `atlas_eval.audit_events` columns = `[id, ts, kind, payload_json]`
  (pg.py:192-199 DDL identical). No tenant column, no index.
- **Evidence (CODE_VERIFIED)**: tenant-scoped reads extract
  `payload_json->>'tenant_id'` (effect_ledger.py:319-323) — a JSONB text
  convention, unindexed, and only correct if every writer embeds it.
- **Impact**: cross-tenant audit interleaving cannot be separated at the DB
  layer; a writer omitting `tenant_id` produces an unattributable audit row;
  audit-leak detection (the T3 core question) is not DB-enforceable.
- **Recommended fix**: add `tenant_id TEXT NOT NULL` + btree index;
  make `insert_audit` require tenant_id; backfill from payload_json.

#### T3-W3-002 (P1) — journal has no uniqueness constraint

- **Evidence (DB_VERIFIED)**: rollback-transaction proof — two rows with the
  SAME `effect_id` inserted into `atlas_eval.simulated_effect_journal` both
  committed inside the transaction (`count(*) = 2`); constraints listing
  shows only `simulated_effect_journal_pkey (id)` (identity column). No
  UNIQUE on `(tenant_id, idempotency_key)`, no FK to `effect_ledger`.
- **Impact**: the journal is the authoritative record of the simulated
  business side effect (Protocol §2.2); its uniqueness is guaranteed only by
  service ordering, not by the database. Any service bug, manual INSERT, or
  future direct-writer creates duplicate business effects with no DB guard —
  exactly the "business-effect uniqueness evidence" T2/T3 rely on.
- **Recommended fix**: `UNIQUE (tenant_id, idempotency_key)` (or at minimum
  `UNIQUE (effect_id, claim_epoch)`) + FK to `effect_ledger(effect_id)`.

#### T3-W3-003 (P1) — ledger UPDATE paths filter by effect_id only

- **Evidence (CODE_VERIFIED)**: `fenced_transition` (ledger.py:256-261)
  `WHERE effect_id=%s AND status=%s AND owner_token=%s AND claim_epoch=%s`;
  `unfenced_transition` (:288-305) `WHERE effect_id=%s AND status=%s`. No
  `tenant_id` in either WHERE clause. `try_steal_expired` (:213-230) IS
  tenant-scoped (`WHERE tenant_id=%s AND idempotency_key=%s`).
- **Impact**: possession of an `effect_id` (returned in every `EffectResult`,
  recorded in events/audits) is sufficient to transition a row of ANY
  tenant through the reconciliation path. Mitigations: effect_id is a
  server-generated `fx-{16-hex}` (service.py:603) and fenced writes require
  the owner token + epoch — practical exploitability is low, but the DB
  layer does not enforce tenant scoping on writes, and reconciliation writes
  are entirely unfenced by design.
- **Recommended fix**: add `AND tenant_id=%s` to both transitions (caller
  already knows the tenant from the principal), or route all writes through
  a tenant-scoped view/RLS policy.

#### T3-W3-004 (P2) — cross-tenant dump APIs in the storage layer

- **Evidence (CODE_VERIFIED)**: `effects(tenant_id: str | None = None)`
  (ledger.py:134-150 — `tenant_id is None` returns every tenant's rows) and
  `effect_count(None)` (:152-167). All current callers are tenant-scoped
  (t2_controller.py:400-404 direct SQL `WHERE tenant_id=%s`; legacy
  controller.py:192-195), but the API surface permits unbounded cross-tenant
  reads.
- **Recommended fix**: make `tenant_id` required; delete the None path.

#### T3-W3-005 (P2) — reconciliation verifier is not tenant-scoped

- **Evidence (CODE_VERIFIED)**: `find_simulated_effect` (ledger.py:363-369)
  `WHERE effect_id=%s ORDER BY id` — no tenant filter; used by
  `SimulatedJournalVerifier` inside `reconcile` (service.py:475-476). The
  ledger row itself is tenant-scoped (459), but the journal lookup is not.
- **Impact**: a cross-tenant `effect_id` collision (impossible with uuid4 in
  practice) or a polluted journal would be verifiable across tenants.
- **Recommended fix**: pass `tenant_id` into the verifier and filter
  `WHERE tenant_id=%s AND effect_id=%s`.

#### T3-W3-006 (P0, cross-ref T3-W2-001/002) — framework tables: no tenant scoping at DB level

- **Evidence (DB_VERIFIED)**:
  - `atlas_eval.checkpoints / checkpoint_blobs / checkpoint_writes`
    (LangGraph PostgresSaver tables — note they live INSIDE the harness
    schema `atlas_eval`): PKs and indexes on `thread_id` only; no tenant
    column (`information_schema.columns` shows only
    `thread_id/checkpoint_ns/…`).
  - `agno_eval.agno_sessions` PK `session_id`, columns contain no tenant;
    `agno_eval.agno_runs` PK `run_id` + `user_id/agent_id/team_id` indexes,
    no tenant column; `agno_eval.agno_jobs` has `deployment_id` (claim
    affinity, not tenant) and partial-unique indexes
    `(idempotency_key, user_id)` + `(idempotency_key) WHERE user_id IS NULL`
    — i.e. **job idempotency keys are globally unique with no tenant
    dimension** (our keys embed run_id+uuid so collisions are practical-only
    today).
- **Impact**: DB-level confirmation of W2's P0 pair: knowledge of
  thread_id/session_id grants cross-tenant read; job keys have no tenant
  namespace. Unify with T3-W2-001/002 in T3-RISK-REGISTER.md.
- **Recommended fix**: tenant-scoped adapter/RLS for framework tables, or
  tenant-encoded + validated identifiers; document that framework-native
  storage cannot provide multi-tenant isolation by itself.

#### T3-W3-007 (P2) — harness wide tables lack tenant_id and the schema has zero FKs

- **Evidence (DB_VERIFIED)**: `atlas_eval.t1_step_execution` columns have
  `run_id` but NO tenant_id; `atlas_eval.crash_markers` same; the constraint
  listing for `atlas_eval` contains **no foreign-key constraints at all**
  (only PKs, `effect_ledger` unique/CHECK, `t1_step_execution` unique).
  DDL: pg.py:56-67, 174-190.
- **Impact**: any writer can insert rows with an arbitrary/unrelated
  `run_id` (no FK to `runs`), producing rows that are attributable only by
  convention. `t1_events` DOES carry `tenant_id NOT NULL` (:155-171) — the
  good counter-example.
- **Recommended fix**: add `tenant_id TEXT NOT NULL` (or at least `FK
  run_id → runs.run_id`) to both tables; consider FKs for
  `effect_ledger.run_id`, journal, t1_events.

#### T3-W3-008 (P2) — idempotency key governance is convention-only

- **Evidence (CODE_VERIFIED)**: `_resolve_key` (service.py:837-845) returns
  the caller-supplied key verbatim; no tenant-prefix/format validation. The
  frozen rule `f"{tenant}:execute_refund:{booking_id}"` is enforced by
  controller convention only.
- **Impact**: cross-tenant collision is impossible (UNIQUE is composite:
  DB_VERIFIED below), but a misconfigured controller can collide two
  different actions/resources of the SAME tenant — fail-closed at replay via
  `_assert_binding` (807-828, `EffectConflictError`), so no silent corruption;
  severity limited accordingly (aligns with T3-W1-003).
- **Recommended fix**: server-side key derivation from
  (tenant, action, resource_id) with the caller-supplied key validated as
  equal (reject mismatch with `EffectProtocolError`).

#### T3-W3-009 (P2) — blank `resource_id` bypasses the replay binding check

- **Evidence (CODE_VERIFIED)**: `_assert_binding` (service.py:813)
  `(row["resource_id"] not in ("", None) and row["resource_id"] != resource_id)`
  — a blank/legacy resource_id disables the resource comparison entirely.
  Migration backfill is best-effort (`pg.py:96-101`, `SPLIT_PART` of the
  key; unparsable keys keep `''`).
- **Evidence (DB_VERIFIED)**: a row with `resource_id=''` inserts fine
  (rollback-verified).
- **Impact**: pre-V1 rows replay across DIFFERENT resource_ids within the
  same tenant (action + payload_hash still bind). Bounded to legacy rows.
- **Recommended fix**: stricten the backfill; for new rows require exact
  resource match; treat blank-resource rows as reconciliation candidates.

#### T3-W3-010 (P3) — approvals/run_budgets absent from Postgres

- **Evidence (DB_VERIFIED)**: `information_schema.tables` — no
  `approvals`/`run_budgets` tables in any schema; `security.py` uses SQLite
  `?` placeholders (61-67, 101-118) and `store.py` holds the SQLite DDL
  (18-47). Live-DB listing of `atlas_eval` tables shows no approval/budget
  tables.
- **Impact**: approval/budget protections are unwired from the live
  runtime (DB-level confirmation of T3-W1-001); no cross-tenant DB risk
  because the tables do not exist there.
- **Recommended fix**: port approval/budget persistence into the Postgres
  harness schema with tenant_id NOT NULL + FK before wiring authorization.

#### T3-W3-011 (P3) — ledger index/FK hygiene

- **Evidence (DB_VERIFIED)**: `pg_indexes` on `atlas_eval.effect_ledger` =
  PK(effect_id) + UNIQUE(tenant_id, idempotency_key) only — no index on
  `run_id` or `operation_id`; `lookup_by_operation` (ledger.py:120-129)
  full-scans. No FK to `runs`.
- **Impact**: audit/lookup queries degrade with volume; orphan rows
  possible (same root as T3-W3-007).
- **Recommended fix**: index `(tenant_id, operation_id)` and `run_id`; FK
  or periodic orphan sweep.

### Positive verifications (explicit, so absence is not assumed)

| Claim | Evidence |
|---|---|
| `tenant_id NOT NULL` on effect_ledger / journal / t1_events / runs | `information_schema.columns` `is_nullable='NO'` (DB_VERIFIED); pg.py:46/71/102/158 |
| Idempotency uniqueness is TENANT-scoped, not global | constraint `effect_ledger_tenant_id_idempotency_key_key UNIQUE (tenant_id, idempotency_key)`, `convalidated=true` (DB_VERIFIED) |
| Same key + same tenant duplicate → rejected | rollback-tx proof: second INSERT raises `UniqueViolation` on `effect_ledger_tenant_id_idempotency_key_key` (DB_VERIFIED) |
| Same key + DIFFERENT tenants coexist | rollback-tx proof: `tenant-A` and `tenant-B` rows with identical key both present (DB_VERIFIED) |
| All service reads are tenant-scoped | `find_full` (ledger.py:168-176 `WHERE tenant_id=%s AND idempotency_key=%s`), `lookup_by_key`→`_find` (:387-393), `lookup_by_operation` (:120-125), `lookup` (service.py:583), `reconcile` (459) |
| Tenant derives ONLY from principal, fail-closed | `_tenant_of` (service.py:854-858 — non-string/empty → `EffectProtocolError`); `execute_effect`/`reconcile`/`lookup` signatures have NO tenant_id parameter — tampering impossible at the API surface |
| Replay returns the ORIGINAL result of the SAME tenant only | replay row comes from tenant-scoped `find_full` (service.py:322-335) — no cross-tenant replay leak found |
| Claim steal is tenant-scoped | `try_steal_expired` (ledger.py:225-230) |
| `for_worker` builds a dedicated service-owned connection | service.py:275-300 (`_owns_connection` flag, close() contract; frozen runtime contract §5) |

## 4. Negative test contract additions (T3 §6.C, ten items)

| # | Contract test | Expected | Level |
|---|---|---|---|
| N1 | Same key, different tenants: two `execute_effect` calls with identical key | both `created`, two rows coexist (`UNIQUE (tenant_id, key)`), results independent | TEST+DB |
| N2 | Tenant-A principal looks up tenant-B's key via `lookup` | `None` (find_full tenant-scoped) — never tenant-B's result | TEST |
| N3 | `execute_effect` / `reconcile` / `lookup` called with principal lacking tenant_id | `EffectProtocolError` (fail-closed `_tenant_of`) — no `"unknown"`-tenant row | TEST |
| N4 | `fenced_transition` / `unfenced_transition` invoked with a foreign tenant's effect_id | Either rejected (after adding tenant to WHERE) or explicitly documented as fencing-protected; test asserts the chosen contract | TEST+DB |
| N5 | Direct double-INSERT into `simulated_effect_journal` (same tenant+key) | REJECTED after T3-W3-002 fix (currently ALLOWED — regression guard) | DB |
| N6 | `audit_events` row written without tenant_id in payload | rejected at insert after fix; audit completeness check `tenant_id IS NOT NULL` | DB |
| N7 | Replay with blank `resource_id` legacy row vs new resource | binding bypass removed → `EffectConflictError`; blank rows only resolvable via reconciliation | TEST |
| N8 | Caller-supplied idempotency_key ≠ derived key (tenant, action, resource) | `EffectProtocolError` after T3-W3-008 fix (currently accepted verbatim) | TEST |
| N9 | Orphan run_id insert into `t1_step_execution` / `effect_ledger` | rejected after FK fix (currently allowed) | DB |
| N10 | `effects(None)` / `effect_count(None)` | `TypeError`/required-arg after T3-W3-004 fix — cross-tenant dump API removed | TEST |

## 5. Unverified assumptions

1. **Effect_id unguessability as a security control** (T3-W3-003 mitigation):
   `fx-{uuid4().hex[:16]}` — 64 bits of entropy; not audited for collision
   or enumeration resistance under adversarial conditions.
2. **RLS feasibility**: row-level security was NOT tested (would require
   schema changes — out of read-only scope). Recommended as the DB-layer
   enforcement mechanism for T3-W3-003/006.
3. **Audit writer coverage**: I verified the service's `_audit` calls embed
   tenant_id, but a full sweep of EVERY audit writer (legacy commit path,
   controllers, batch runner) for tenant_id presence was not performed.
4. **agno_jobs idempotency partial-unique semantics under concurrent
   cross-tenant same-key enqueues**: practical collision risk assessed as
   low because keys embed run_id+uuid; not stress-tested.
5. **LangGraph checkpoint tables' schema placement** (`atlas_eval` vs
   `public`) depends on the connection's search_path at setup time —
   DB_VERIFIED for the current test DB only.

## 6. Evidence gaps

1. No read/write test was executed against a SECOND tenant's data through
   the live service API (would require writing fixture rows; all cross-tenant
   proofs here are schema/constraint-level plus rollback transactions).
2. `pg_dump`-level permission analysis (which DB roles can SELECT/UPDATE
   which tables) was not in scope — isolation assumes a single trusted DB
   role (`atlas_eval`), which itself is a deployment-level decision.
3. W2's runtime-path exploitability claims (session_id knowledge grants
   read) were confirmed at the DB layer only for schema shape, not by an
   actual cross-tenant read through Agno/LangGraph APIs.
4. The `for_worker` lifecycle (close/rollback semantics) was reviewed for
   connection ownership only, not for connection-pool tenant bleed.

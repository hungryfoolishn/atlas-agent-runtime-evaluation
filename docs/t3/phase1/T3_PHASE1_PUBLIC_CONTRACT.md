# T3 Phase 1 — Public Contract (Window 1: Security Context + Database Isolation)

Status: **FROZEN — T3 Phase 1 Public Contract V1** (master review passed
2026-12-12: covers task brief Phase 1.0.B in full; M1-M9 migration policy
incl. quarantine compliant with the no-unknown-tenant rule; W2 adapter
implementation approved against the frozen §4 Repository API). Baseline `b4c3414` (Phase 0 gate ACCEPTED; isolation
architecture V1 frozen).
Branch: `codex/t3p1-w1-security-db`. Owner files (contract §7): this
document, `src/atlas_eval/security_context.py` (new), `run_registry.py`
(new), `effects/service.py`, `pg.py` (migration), `tests/test_t3_security.py`
(new).

Inputs: `docs/t3/phase0/W1_TENANT_SECURITY_CONTEXT_DESIGN.md` (frozen),
`docs/t3/phase0/W4_DATABASE_AND_TESTING_CONTRACT.md` §1-§2 (ownership tree,
migration pattern, quarantine policy), `T3_RISK_REGISTER.md`
(T3-R-003..013), `T3_RUNTIME_ISOLATION_CONTRACT_V1.md`.

---

## 1. SecurityContext schema (frozen)

```python
# src/atlas_eval/security_context.py
@dataclass(frozen=True, slots=True)
class SecurityContext:
    tenant_id: str
    principal_id: str
    principal_type: str        # "controller" | "worker" | "test"
    roles: frozenset[str]      # e.g. {"effect_operator"}; empty = read-only
    request_id: str            # controller-issued per-run correlation id
    authentication: str        # "harness_server_issued" | "test_override"
    issued_at: str             # UTC ISO-8601 (config generation time)
    context_fingerprint: str   # sha256, defined below
```

- **Trusted fields** (source = run config written by the controller + Run
  Registry row; NEVER from model args, tool args, framework state, or any
  client-supplied structure): `tenant_id`, `principal_id`,
  `principal_type`, `roles`, `request_id`, `authentication`.
- **Derived fields** (computed at construction, never supplied):
  `context_fingerprint = canonical_payload_hash({tenant_id, principal_id,
  principal_type, sorted(roles), request_id, authentication, issued_at})`
  using `atlas_eval.effects.canonical.canonical_payload_hash`.
  `permissions` are DERIVED from roles via a frozen role->permission map
  (`effect_operator -> {effect:execute, effect:reconcile}`);
  `read_only -> {}`. Permissions are a convenience expansion of roles, not
  an independent authority — the role set remains the source of truth.
- **Forbidden from callers**: every field above is forbidden from
  model/tool args, framework state, and HTTP/query payloads. The only
  construction paths are (a) worker startup from validated run config +
  Run Registry row, (b) the gated test override.
- **Fingerprint positioning**: integrity/correlation handle (tamper
  evidence + audit correlation + recovery drift detection). NOT a
  capability token; grants nothing by itself.
- **Test override**: `authentication="test_override"` requires env
  `ATLAS_EVAL_ALLOW_TEST_OVERRIDE=1` at construction time; without it,
  construction raises. Overrides never enter the Run Registry as
  `harness_server_issued`.

### 1.1 Fail-closed construction rules

| Condition | Behavior |
|---|---|
| `tenant_id` missing / empty / whitespace-only / case-insensitive `"unknown"` | `SecurityContextError("missing_or_invalid_tenant")` — never defaults |
| `principal_id` missing/empty | `SecurityContextError("missing_principal")` |
| `roles` not a collection of non-empty strings | `SecurityContextError("invalid_roles")` |
| `authentication="test_override"` without env gate | `SecurityContextError("test_override_disabled")` |
| `issued_at` older than `context_max_age_s` (default 86400) at recovery validation | `ContextExpiredError` (§6 recovery flow) |
| fingerprint mismatch vs Run Registry | `FingerprintMismatchError` (§6) |

Effect actions additionally require `role_denied`-checked membership
(`effect_operator`) at authorization layer L3 — an existing context with
empty roles may execute read-only steps but never effects.

---

## 2. Run Registry (persistent run ↔ tenant ↔ principal binding)

### 2.1 Schema (extends existing `atlas_eval.runs`; W4 §1.2 anchor)

```sql
ALTER TABLE atlas_eval.runs
    ADD COLUMN IF NOT EXISTS principal_id        TEXT,
    ADD COLUMN IF NOT EXISTS principal_type      TEXT,
    ADD COLUMN IF NOT EXISTS roles               TEXT[],
    ADD COLUMN IF NOT EXISTS request_id          TEXT,
    ADD COLUMN IF NOT EXISTS security_fingerprint TEXT,
    ADD COLUMN IF NOT EXISTS issued_at           TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS auth_level          TEXT NOT NULL
        DEFAULT 'harness_server_issued';
```

Status lifecycle reuses the existing `runs.status` column with the frozen
set `registered -> running -> completed | failed | rejected`
(`rejected` = security refusal terminal state, added by this contract).

### 2.2 Rules

- **Server-side creation entry**: `RunRegistry.register_run(...)` is called
  by the controller ONLY (before worker spawn). Workers NEVER create runs.
- **Binding immutability**: `tenant_id` and `security_fingerprint` are
  immutable after registration — enforced by a Postgres trigger (raises on
  change of either column) plus app-layer discipline. Attempted change ->
  `security_rejected` audit + `SecurityConflictError`.
- **Duplicate creation handling**: `register_run` with an existing
  `run_id` re-derives the fingerprint; identical -> return the existing
  row (idempotent retry); differing tenant/principal/roles ->
  `SecurityConflictError("duplicate_run_conflict")` + audit.
- **Recovery re-validation**: `validate_recovery(security)` (§6.3).
- **Orphan resources**: any `runtime_state_bindings`/effect/journal row
  whose `(run_id)` has no registry row, or whose tenant disagrees with the
  registry, is quarantined by migration (W4 §2.2) and refused by
  `assert_resource_ownership` at runtime (`unbound_resource` /
  `tenant_mismatch`) + `security_rejected` audit.

---

## 3. runtime_state_bindings schema

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.runtime_state_bindings(
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id         TEXT NOT NULL,
    tenant_id      TEXT NOT NULL,
    resource_type  TEXT NOT NULL,   -- 'langgraph_thread' | 'agno_session' | 'agno_run' | 'agno_job'
    external_id    TEXT NOT NULL,   -- thread_id | session_id | agno run id | job id
    created_by     TEXT NOT NULL DEFAULT 'controller',  -- 'controller' | 'worker'
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (resource_type, external_id),
    UNIQUE (run_id, resource_type, external_id),
    FOREIGN KEY (run_id, tenant_id) REFERENCES atlas_eval.runs(run_id, tenant_id)
);
CREATE INDEX IF NOT EXISTS idx_bindings_external
    ON atlas_eval.runtime_state_bindings(resource_type, external_id);
CREATE INDEX IF NOT EXISTS idx_bindings_tenant
    ON atlas_eval.runtime_state_bindings(tenant_id);
CREATE INDEX IF NOT EXISTS idx_bindings_run
    ON atlas_eval.runtime_state_bindings(run_id);
```

- `resource_type` includes all four values from the task spec; the hot path
  is adapter lookup `(resource_type, external_id)` (unique index serves
  it); recovery lists by `run_id`; migration validation counts by tenant.
- `(run_id, tenant_id)` composite FK requires `runs` to gain
  `UNIQUE (run_id, tenant_id)` (migration M2).

---

## 4. Repository API (`src/atlas_eval/run_registry.py`, new)

Transaction semantics (global): the repository is a NON-COMMITTING
storage layer (same discipline as `EffectLedger` — it never commits).
Single-statement methods run in the caller's transaction; composite
atomic operations (`register_run`, `assert_resource_ownership` with its
audit write) open an explicit `conn.transaction()` block and commit at
exit, per the EffectService phase pattern.

### 4.1 Types

```python
@dataclass(frozen=True, slots=True)
class RunRecord:
    run_id: str; tenant_id: str; candidate: str; status: str
    principal_id: str; principal_type: str; roles: frozenset[str]
    request_id: str | None; security_fingerprint: str
    issued_at: str | None; auth_level: str

@dataclass(frozen=True, slots=True)
class BindingRecord:
    run_id: str; tenant_id: str; resource_type: str; external_id: str

@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    allowed: bool; layer: str; reason: str | None
```

Exceptions (all subclass `SecurityError`): `SecurityContextError`,
`SecurityConflictError`, `SecurityRejection(layer, reason)`,
`RecoveryValidationError(reason)`, `ContextExpiredError`,
`FingerprintMismatchError`.

### 4.2 Methods

| Method | Parameters | Returns | Exceptions | Transaction semantics |
|---|---|---|---|---|
| `register_run(*, run_id, tenant_id, principal_id, principal_type, roles, request_id=None, candidate=None, auth_level="harness_server_issued")` | all server-derived | `RunRecord` | `SecurityContextError` (invalid fields), `SecurityConflictError` (duplicate w/ different fingerprint) | atomic block: INSERT run row (ON CONFLICT idempotent-identical path) + fingerprint computation; caller-visible only after commit |
| `get_run(run_id)` | run_id | `RunRecord \| None` | — | read; non-committing |
| `create_binding(*, run_id, tenant_id, resource_type, external_id, created_by="controller")` | — | `BindingRecord` | `SecurityConflictError` (external id bound to different run/tenant), `SecurityRejection("run_not_registered")` | atomic block: registry existence check + insert ON CONFLICT; refuses when existing binding disagrees |
| `get_binding(resource_type, external_id)` | — | `BindingRecord \| None` | — | read |
| `assert_resource_ownership(resource_type, external_id, *, tenant_id)` | — | `BindingRecord` | `SecurityRejection("unbound_resource"/"tenant_mismatch")` + `security_rejected` audit (same atomic block) | atomic block |
| `authorize_tool(security, *, action, resource_id, required_role, expected_effect_key=None, resource_tenant_id=None)` | SecurityContext | `AuthorizationDecision` | never raises for policy refusals (returns decision); `SecurityContextError` only for malformed context | read + audit-on-refusal (atomic block) |
| `validate_recovery(security)` | SecurityContext | `RunRecord` | `RecoveryValidationError("run_not_registered"/"tenant_mismatch"/"principal_mismatch"/"roles_changed"/"fingerprint_mismatch")`, `ContextExpiredError` | read |
| `append_audit_event(*, tenant_id, run_id, kind, payload) -> None` | tenant_id NOT NULL post-M5 | None | `SecurityContextError` on missing tenant | non-committing single INSERT (tenant_id column + payload_json dual-write) |

### 4.3 `authorize_tool` layer order (frozen)

L1 authentication -> L2 tenant membership -> L3 role -> L4 resource
ownership -> L6 idempotency integrity (L5 approval is a reserved layer,
not wired in Phase 1). Short-circuit on first refusal; every refusal is
audited as `security_rejected` with `{tenant_id, run_id, layer, reason}`.
Refusal codes: `missing_security_context`, `invalid_security_context`,
`tenant_mismatch`, `unbound_resource`, `role_denied`, `resource_not_owned`,
`idempotency_key_mismatch`, `booking_id_mismatch`.

---

## 5. Migration list (pg.py::ensure_harness_schema; each step idempotent)

Order is binding — later steps depend on earlier constraints.

| # | Migration | Details |
|---|---|---|
| M1 | `runs` registry columns | §2.1 ALTER (IF NOT EXISTS). Backfill: existing rows -> `principal_id='controller-legacy'`, `principal_type='controller'`, `roles=ARRAY['effect_operator']` (historical formal runs executed effects), `request_id=NULL`, `auth_level='harness_server_issued'`, `issued_at=created_at`, `security_fingerprint=<computed from backfilled fields>`; rows created before this contract keep running. |
| M2 | `runs` composite anchor | `UNIQUE (run_id, tenant_id)` (DO-block guarded). |
| M3 | `runtime_state_bindings` | CREATE TABLE + 3 indexes (§3); historical backfill: derive run_id from thread/session ids (`t1-/t2-{run_id}`) joined against `runs`; non-derivable ids -> quarantine (see below); bindings for framework tables only — framework schemas themselves are NOT altered (W4 §2.9). |
| M4 | `t1_step_execution` + `crash_markers` tenant column | ADD `tenant_id TEXT`; backfill `UPDATE ... FROM runs WHERE 表.run_id=runs.run_id`; CHECK (`tenant_id <> ''`) NOT VALID -> VALIDATE; SET NOT NULL; `t1_step_execution` UNIQUE extended to `(tenant_id, run_id, step_id, attempt)`; both gain composite FK -> runs (W4 §2.5). |
| M5 | `audit_events` tenant + run columns | ADD `tenant_id TEXT`, `run_id TEXT`; backfill from `payload_json->>'tenant_id'` / `->>'run_id'` (W3-verified convention); rows lacking a tenant -> `quarantine_audit_events`; CHECK + NOT NULL; indexes `(tenant_id)`, `(run_id)`. Dual-write rule: new code writes BOTH column and payload key during Phase 1 (old readers keep working). |
| M6 | `simulated_effect_journal` tenant constraints | ADD `tenant_id TEXT`; backfill from `SPLIT_PART(idempotency_key,':',1)` CROSS-CHECKED against `effect_ledger.tenant_id` by idempotency_key; mismatch/missing -> `quarantine_simulated_effect_journal`; `UNIQUE (tenant_id, idempotency_key, claim_epoch)` (T3-R-006); composite FK `(effect_id, tenant_id) -> effect_ledger(effect_id, tenant_id)`. |
| M7 | `effect_ledger` binding hardening | composite FK `(run_id, tenant_id) -> runs`; index `(tenant_id)` (unique `(tenant_id, idempotency_key)` already exists and serves filtering). UPDATE-path tenant filter (`AND tenant_id=%s`) is CODE (effect_ledger.py, this window), not DDL. |
| M8 | append-only enforcement | `REVOKE UPDATE, DELETE, TRUNCATE ON atlas_eval.t1_events, atlas_eval.audit_events, atlas_eval.crash_markers FROM atlas_eval` (W4 §2.6; rollback = GRANT). Rollback of DDL additions = DROP (no data destruction). |
| M9 | `runs` immutability trigger | trigger function raising on `tenant_id`/`security_fingerprint` change (contract §2.2); DB_VERIFIED by probe test. |

### 5.1 Historical data migration policy (all migrations)

1. **Verifiable ownership -> migrate**: rows whose tenant is derivable and
   cross-checkable (runs join / payload extraction / key-segment +
   ledger cross-check) are backfilled in place; the migration report
   records before/after counts per table and per rule.
2. **Indeterminable -> quarantine**: rows with no derivable tenant go to
   `atlas_eval.quarantine_<table>` (same structure + `quarantined_at` +
   `reason`), removed from the source table, excluded from every read
   path, never auto-restored. **Writing `tenant_id='unknown'` is
   FORBIDDEN anywhere.**
3. **Count validation**: migration writes a report row set
   (`migration_report` payload in audit_events) with per-table
   {before, backfilled, quarantined, after} counts; after == backfilled +
   quarantined + pre-existing-tenant rows, exactly.
4. **Idempotent re-run**: second execution produces zero changes (verified
   by before/after snapshot equality).
5. **Rollback boundary**: added columns/constraints/indexes/tables are
   DROP-able; REVOKE rolls back via GRANT; quarantine is NOT rolled back
   (manual review only).
6. **Stop-write window**: single-phase stop-write migration (W4 §2.9);
   harness test data is disposable; no dual-write except the audit_events
   column+payload dual-write above.


---

## 6. Fail-closed rules, authorization order, recovery flow, error codes

### 6.1 Fail-closed rules (runtime behavior after Phase 1)

| Rule | Behavior | Closes |
|---|---|---|
| FC-1 | run config without `tenant_id` (or `unknown`/blank) -> worker refuses BEFORE any DB write | T3-R-004 |
| FC-2 | effect action without `effect_operator` role -> `role_denied` refusal at L3 | T3-R-003 |
| FC-3 | tool invoked without a server-issued SecurityContext -> `missing_security_context` | T3-R-013 |
| FC-4 | registry row missing / fingerprint or tenant mismatch at recovery -> refuse + crash marker `worker_error:<reason>` + audit | T3-R-008 |
| FC-5 | framework state id unbound / bound to another tenant -> adapter refuses (`unbound_resource` / `tenant_mismatch`) | T3-R-001/002 usage-side |
| FC-6 | TEST_OVERRIDE without env gate -> refuse at construction | T3-W1-004 |
| FC-7 | every ledger/journal/audit write carries the principal-derived tenant; storage-layer reads and transitions filter `AND tenant_id=%s` | T3-R-005/006/007/009/010 |

### 6.2 Authorization call order (frozen)

L1 authentication -> L2 tenant membership -> L3 role -> L4 resource
ownership -> (L5 approval, reserved) -> L6 idempotency integrity.
Short-circuit on first refusal; layer+reason audited; no boolean collapse.
Call sites (Stage 2 wiring, cross-window coordinated): DeepAgents
`execute_refund_tool` (t1_runtime.py:182), Agno `execute_refund`
(t1_runtime.py:534), stub `execute_refund` (_t2_stub_worker.py:~131),
read-only step tools (L1-L2 only), `EffectService.execute_effect` keeps
`_tenant_of` fail-closed as defense-in-depth.

### 6.3 Recovery validation flow (frozen)

```
worker attempt >= 1 starts
  -> Reconstruct SecurityContext from validated config (fail-closed FC-1)
  -> validate_recovery(security):
       registry row exists?            else run_not_registered
       tenant_id == registry.tenant?   else tenant_mismatch
       principal_id/roles match?       else principal_mismatch / roles_changed
       fingerprint match?              else fingerprint_mismatch
       issued_at within max age?       else context_expired
  -> state access ONLY via tenant-scoped bindings (FC-5)
  -> Agno claim restricted to the run-bound job (foreign -> terminal-fail + audit)
  -> any refusal: crash marker worker_error:<reason> + security_rejected audit
```

### 6.4 Error codes (frozen set)

`missing_or_invalid_tenant`, `missing_principal`, `invalid_roles`,
`test_override_disabled`, `context_expired`, `fingerprint_mismatch`,
`missing_security_context`, `invalid_security_context`, `tenant_mismatch`,
`unbound_resource`, `role_denied`, `resource_not_owned`,
`idempotency_key_mismatch`, `booking_id_mismatch`, `run_not_registered`,
`duplicate_run_conflict`, `context_mismatch`, `principal_mismatch`,
`roles_changed`.

### 6.5 T2 Effect Protocol compatibility constraints (no regression)

1. Effect Protocol V1 frozen semantics untouched: state machine transitions,
   canonical hash, exception taxonomy, claim fencing, T1/T2/T3 phase
   transactions (R1/R3/R7 in W4 §5.2).
2. `EffectService.execute_effect/reconcile/lookup` signatures UNCHANGED;
   tenant continues to come exclusively from the principal (R1-R4).
3. `runtime_state_bindings` registration must not alter thread/session id
   derivation rules (`t1-/t2-{run_id}` namespaces frozen) (R5/R6).
4. `audit_events` dual-writes column + payload key during Phase 1 so
   existing payload-based readers remain functional (R7 evidence chains).
5. Full T2 regression suite (R1-R8 per W4 §5.2) must stay green after the
   migration lands; the migration adds columns/constraints only and MUST
   NOT rewrite rows' tenant bindings.
6. The exclusive-connection rule (EffectService) is unchanged; the Run
   Registry repository shares the same non-committing storage discipline.

---

## 7. Stage 2 implementation plan (executed AFTER master freeze)

| Order | Deliverable | Owner file |
|---|---|---|
| S2-1 | `security_context.py`: SecurityContext + fail-closed construction + fingerprint | security_context.py |
| S2-2 | `run_registry.py`: repository per §4 | run_registry.py |
| S2-3 | `pg.py` migrations M1-M9 + quarantine tables + report | pg.py |
| S2-4 | `effects/service.py`: tenant-scoped transitions (`AND tenant_id=%s`), tenant-filtered reconcile verifier, tenant-mandatory read APIs | effects/service.py |
| S2-5 | `tests/test_t3_security.py`: NT-8..NT-15 + migration isolation (T3-L) + registry/bindings unit + T2 regression hook | tests/test_t3_security.py |

Cross-window dependencies (not this window): authorize_tool call-site
wiring in t1_runtime/_t2_stub_worker (window 2), tenant-scoped state
adapter consumption in t1_worker (window 3), controller registration calls
(t2_controller, window 4).

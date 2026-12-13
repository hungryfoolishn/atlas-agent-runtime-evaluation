# T6 Budget Database Schema V1

Status: **FROZEN PREFLIGHT DESIGN** for Phase 1 implementation. Schema names may be adjusted only by a contract amendment, but the invariants below are fixed.

## 1. Design principles

- PostgreSQL is the admission authority; no runtime may use check-then-charge counters as the primary control.
- All tenant-visible state carries `tenant_id NOT NULL`, participates in the existing FORCE RLS policy mechanism and uses composite `(run_id, tenant_id)` references to the immutable `runs` identity.
- Policy definitions are platform/server-managed and immutable. They are not writable by model/tool/job input.
- Budget accounting is separate from `effect_ledger`. `effect_ledger` answers business side-effect truth; budget tables answer resource consumption.
- Every state mutation writes an audit row in the same transaction.
- Terminal and `UNKNOWN` states have database-enforced metadata, avoiding the T5 P2-02 insert-hardening gap.

## 2. Tables

### 2.1 `budget_policies`

Immutable server catalog. It may be read by the budget service; it is not tenant-visible mutable state.

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.budget_policies (
    policy_id       TEXT NOT NULL,
    policy_version  TEXT NOT NULL,
    dimension       TEXT NOT NULL,
    scope           TEXT NOT NULL CHECK (scope IN ('tenant','run','operation')),
    tool_id         TEXT,
    unit            TEXT NOT NULL,
    limit_value     NUMERIC(20,4) NOT NULL CHECK (limit_value >= 0),
    estimate_kind   TEXT NOT NULL CHECK (estimate_kind IN ('fixed','floor','provider','executor','derived')),
    estimate_value  NUMERIC(20,4) NOT NULL CHECK (estimate_value >= 0),
    window_seconds  BIGINT CHECK (window_seconds IS NULL OR window_seconds > 0),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (policy_id, policy_version, dimension, scope)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_budget_policy_tool
    ON atlas_eval.budget_policies(policy_id, policy_version, dimension, scope, COALESCE(tool_id, ''));
```

Rules:

- New policy = new immutable `policy_version`; no UPDATE/DELETE.
- `dimension` vocabulary: `token`, `model_call`, `tool_call`, `per_tool_call`, `time`, `cost`, `concurrency`, `subagent`, `retry`.
- `per_tool_call` requires `tool_id`.
- `cost` policy must reference a `price_version` through a price catalog or carry the frozen price in `estimate_value` with a version identity.
- Rate-window storage is permitted, but enforcement is not authorized in Phase 1.

### 2.2 `budget_state`

Admission ledger for one tenant/run scope and dimension. Tenant scope has `run_id IS NULL`; run scope has non-null run identity.

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.budget_state (
    budget_id        TEXT PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    run_id           TEXT,
    scope_type       TEXT NOT NULL CHECK (scope_type IN ('tenant','run','operation')),
    dimension        TEXT NOT NULL,
    tool_id          TEXT,
    policy_id        TEXT NOT NULL,
    policy_version   TEXT NOT NULL,
    limit_value      NUMERIC(20,4) NOT NULL CHECK (limit_value >= 0),
    reserved_amount  NUMERIC(20,4) NOT NULL DEFAULT 0 CHECK (reserved_amount >= 0),
    committed_amount NUMERIC(20,4) NOT NULL DEFAULT 0 CHECK (committed_amount >= 0),
    released_amount  NUMERIC(20,4) NOT NULL DEFAULT 0 CHECK (released_amount >= 0),
    deadline_at      TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, run_id, scope_type, dimension, COALESCE(tool_id, ''))
);

CREATE INDEX IF NOT EXISTS idx_budget_state_tenant
    ON atlas_eval.budget_state(tenant_id, dimension, scope_type);
```

For `scope_type='run'`, a composite foreign key `(run_id, tenant_id) REFERENCES atlas_eval.runs(run_id, tenant_id)` is required. Tenant-scope rows intentionally have `run_id IS NULL` and are protected by tenant RLS rather than a run FK.

Admission invariant, checked while both relevant rows are locked:

```sql
reserved_amount + committed_amount - released_amount + :new_estimate <= limit_value
```

`deadline_at` is required for run-scope `time` state.

### 2.3 `budget_reservations`

Authoritative reservation state row.

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.budget_reservations (
    reservation_id      TEXT PRIMARY KEY,
    budget_id           TEXT NOT NULL REFERENCES atlas_eval.budget_state(budget_id),
    tenant_budget_id    TEXT NOT NULL REFERENCES atlas_eval.budget_state(budget_id),
    tenant_id           TEXT NOT NULL,
    run_id              TEXT NOT NULL,
    operation_id        TEXT NOT NULL,
    idempotency_key     TEXT NOT NULL,
    dimension           TEXT NOT NULL,
    tool_id             TEXT,
    parent_operation_id TEXT,
    estimated_amount    NUMERIC(20,4) NOT NULL CHECK (estimated_amount > 0),
    actual_amount       NUMERIC(20,4),
    status              TEXT NOT NULL CHECK (status IN ('RESERVED','COMMITTED','RELEASED','UNKNOWN')),
    owner_token         TEXT,
    claim_epoch         BIGINT NOT NULL DEFAULT 0,
    owner_expires_at    TIMESTAMPTZ,
    policy_id           TEXT NOT NULL,
    policy_version      TEXT NOT NULL,
    price_version       TEXT,
    measurement_source  TEXT,
    approximate         BOOLEAN NOT NULL DEFAULT false,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at          TIMESTAMPTZ,
    reconciled_at       TIMESTAMPTZ,
    UNIQUE (tenant_id, idempotency_key),
    FOREIGN KEY (run_id, tenant_id)
        REFERENCES atlas_eval.runs(run_id, tenant_id)
);

CREATE INDEX IF NOT EXISTS idx_budget_reservations_run
    ON atlas_eval.budget_reservations(tenant_id, run_id, status);
CREATE INDEX IF NOT EXISTS idx_budget_reservations_budget
    ON atlas_eval.budget_reservations(budget_id, status);
```

Required checks/triggers:

- `dimension='per_tool_call'` requires `tool_id`.
- `dimension='cost'` requires `price_version`.
- `status='RESERVED'` requires `owner_token`, positive `claim_epoch` and future-enough `owner_expires_at`.
- `status='COMMITTED'` requires `actual_amount`, `measurement_source`, `settled_at`; `approximate` may be true.
- `status='RELEASED'` requires `measurement_source`, `settled_at` and a release reason encoded in the audit payload.
- `status='UNKNOWN'` requires `owner_expires_at` or crash evidence reference and no live owner claim.
- A `BEFORE INSERT` trigger rejects terminal rows inserted directly outside the service. A `BEFORE UPDATE` trigger enforces the transition table.

### 2.4 `budget_usage_records`

Append-only measurement/settlement evidence.

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.budget_usage_records (
    usage_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reservation_id     TEXT NOT NULL REFERENCES atlas_eval.budget_reservations(reservation_id),
    tenant_id          TEXT NOT NULL,
    run_id             TEXT NOT NULL,
    operation_id       TEXT NOT NULL,
    dimension          TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('observation','settlement')),
    estimated_amount   NUMERIC(20,4) NOT NULL CHECK (estimated_amount >= 0),
    actual_amount      NUMERIC(20,4) CHECK (actual_amount >= 0),
    measurement_source TEXT NOT NULL,
    price_version      TEXT,
    approximate        BOOLEAN NOT NULL DEFAULT false,
    detail_json        JSONB,
    recorded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (reservation_id, kind, measurement_source)
);
```

`detail_json` must be redacted and must never contain approval tokens, client identity claims or executable business payloads. Corrections are new rows; rows are append-only.

## 3. Uniqueness and idempotency

- Canonical reservation uniqueness: `(tenant_id, idempotency_key)`.
- The idempotency key is tenant-prefixed and embeds run, budget, dimension and logical call identity. The W2 shorthand `(budget_id, kind, idempotency_key)` is therefore satisfied by construction and is not a second database constraint.
- Authoritative settlement uniqueness: one `settlement` usage row per `(reservation_id, measurement_source)`.
- Effect replay must find the original reservation and settle at zero incremental cost; it must not create a new reservation.
- Owner fencing uses `owner_token + claim_epoch + owner_expires_at`, analogous to the existing T2 effect claim.

## 4. Transaction boundaries

### 4.1 Reserve

One service-owned transaction locks run then tenant `budget_state` rows, verifies both headroom checks, inserts the reservation idempotently, updates both ledger rows and writes `budget_reserved`. `lock_timeout` and bounded retries are required. On timeout, fail closed and audit `budget_denied`.

### 4.2 Settle

One transaction updates the reservation status/actual amount, inserts the settlement usage record, updates run/tenant ledger amounts and writes `budget_settled` or `budget_released`. Audit failure rolls back everything.

### 4.3 Reconcile/sweep

One transaction per reservation. The verifier result, reservation transition, usage record and audit row commit together. Inconclusive results remain `UNKNOWN`; expired UNKNOWN may be conservatively committed at estimate.

## 5. RLS and migration

- Add tables in the ordered schema migration before `_apply_rls_policies` so tenant-visible tables receive FORCE RLS.
- `budget_policies` is platform catalog data and is protected by server-only write privileges; it must not be exposed as tenant-writable state.
- Probe tests must verify:
  - `budget_state` and `budget_reservations` are `relrowsecurity = true` and `relforcerowsecurity = true`.
  - cross-tenant selects return no rows.
  - `'unknown'` tenant is forbidden.
  - direct terminal-state inserts are rejected.
  - audit failure rolls back state mutation.
- Existing tables `runs`, `effect_ledger` and `approval_requests` are not altered.

## 6. Relationship to existing ledgers

| Concern | Effect Ledger (T2) | Budget Schema (T6) |
|---|---|---|
| Truth | business effect happened | resource was reserved/consumed |
| Identity namespace | business idempotency key | budget resource key, separate prefix |
| Terminal states | `COMMITTED` / `REJECTED` etc. | `COMMITTED` / `RELEASED` |
| Unknown | outcome unconfirmable; no blind retry | consumption unobservable; verifier/sweep only |
| Replay | returns original result | zero incremental cost settlement |
| Approval | consumed inside effect transaction | budget DENY happens before approval consumption |

The same `operation_id` may link evidence across ledgers, but neither ledger owns or mutates the other.

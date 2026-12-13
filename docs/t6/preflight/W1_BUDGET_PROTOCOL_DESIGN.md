# T6 W1 — Server-Authoritative Budget Protocol Design (PostgreSQL)

Status: DESIGN PROPOSAL (documentation-only preflight; no code changes)
Baseline: `7434e00` on `codex/t6-w1-budget`
Companion documents: `W1_BUDGET_PROTOCOL_AUDIT.md` (evidence, gaps G1-G15),
`W1_BUDGET_RISK_REGISTER.md` (risks R1-R18).

Design goal: a server-authoritative Budget Protocol for the Postgres harness
that (a) rejects work BEFORE it starts when policy is exhausted, (b) accounts
for consumption idempotently under crash, retry, recovery, and concurrency,
and (c) preserves T1 recovery, T2 effect idempotency, T3 tenant isolation, T4
authorization, and T5 approval semantics unchanged.

Non-goals: replacing the T2 effect ledger (§5.6 separates the two), metering
inside framework-owned persistence (T3 isolation contract keeps framework
state framework-owned), or adding a rate-limit window algorithm in W1 (the
dimension is specified; windowing is implementation-deferred with an explicit
protocol surface).

---

## 1. Protocol concepts

| Concept | Definition | Authority |
|---|---|---|
| Policy | A versioned limit set per scope (`tenant`, `run`, `operation`) and dimension. `policy_id + policy_version` is frozen onto every budget row at creation (T5 pattern: `pg.py:1837`, `docs/t5/T5_APPROVAL_CONTRACT.md:29`) | Server-side policy table; never caller-supplied (audit G2) |
| Reservation | An atomic, TTL-bound hold against one budget scope for one operation, created BEFORE the measured work starts. Identified by `(tenant_id, idempotency_key)` | Budget service (exclusive connection, T2 pattern `service.py:397-411`) |
| Budget Ledger | Aggregate accounting rows per scope+dimension: reserved, committed, released amounts. The ledger is derived from settled reservations but is authoritative for admission (row-locked) | Budget service |
| Usage Record | A measurement observation (estimated vs actual) attached to a reservation, with `measurement_source` and `price_version` | Budget service; sources: provider report, executor report, journal verifier, conservative sweep |
| Settlement | The fenced transition of a reservation to a terminal state (`COMMITTED` or `RELEASED`) plus its usage record — one transaction | Budget service |
| Exhaustion | A server DENY decision with a stable reason code (`budget_exhausted`, `concurrency_exhausted`, `retry_budget_exhausted`, `budget_policy_missing`), audited, and terminal for the operation unless policy defines a new scope | Authorization boundary (§5) |
| Reconciliation | Verifier-gated resolution of `UNKNOWN` reservations and of usage records missing after provider loss | Budget service sweep (§9) |

Principles carried over from frozen T1-T5 code:

- Storage layer never commits; composite operations own explicit
  transactions (`service.py:397-411`; `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:151-156`).
- Every write carries a validated, server-derived `tenant_id`; FORCE RLS
  applies automatically to any new table carrying the column
  (`pg.py:1703-1769`). `tenant_id='unknown'` stays forbidden
  (`pg.py:1682-1700`).
- Identity immutability: budget scopes bind to `(run_id, tenant_id)` with
  composite FKs to `runs(run_id, tenant_id)` (M2 anchor), never to mutable
  framework state.
- Fencing: `owner_token + claim_epoch + owner_expires_at` exactly as the T2
  effect claim (`pg.py:308-317`; `effect_ledger.py:305-361`).
- Fail-closed: missing policy, missing budget scope, or failed audit write
  DENY the operation (mirrors `approval.py` fail-closed lifecycle and the
  audit-escapes-and-rolls-back rule `approval.py:423-436`).

---

## 2. Reservation state machine

### 2.1 Chosen states: RESERVED / COMMITTED / RELEASED / UNKNOWN

| State | Meaning | Amount treatment |
|---|---|---|
| `RESERVED` | Hold is live; measured work may be in flight; owned by one claim (`owner_token`, `claim_epoch`, `owner_expires_at`) | `estimated_amount` counted against the ledger as `reserved_amount` |
| `COMMITTED` | Consumption settled; actual usage recorded | ledger moves `estimated -> actual` (`committed_amount`); terminal |
| `RELEASED` | Hold returned without consumption (provider never started, tool refused before dispatch, reconciliation proved not-executed) | `reserved_amount` returned; `released_amount` incremented; terminal |
| `UNKNOWN` | Outcome unobservable (crash after dispatch, lost provider report, interrupted stream); no live claim | hold FROZEN (neither consumed nor returned) until reconciliation or sweep settles it |

Terminal states: `COMMITTED`, `RELEASED`. There is no generic
`UNKNOWN -> RESERVED` retry path — the same rule as the T2 effect protocol
(`service.py:41-58`: "deliberately NO generic (UNKNOWN, PENDING) retry path").
`UNKNOWN -> RELEASED` requires a verifier (`confirmed_not_executed`);
`UNKNOWN -> COMMITTED` requires a verifier (`confirmed_consumed`); an
unresolved sweep settles `UNKNOWN -> COMMITTED` at the estimated amount
(conservative; §9.3).

### 2.2 Comparison with the alternatives

| Option | Assessment |
|---|---|
| **A. RESERVED/COMMITTED/RELEASED/UNKNOWN (chosen)** | Matches the real budget lifecycle: admission (RESERVED), consumption (COMMITTED), refund (RELEASED), unobservable outcome (UNKNOWN). RELEASED is semantically necessary: budgets must refund unused holds, which an effect-protocol-shaped `REJECTED` conflates with business refusal. UNKNOWN is necessary: streaming interruption and provider-usage loss are unobservable outcomes, and hiding them (auto-refund or auto-commit) would either over-limit honest work or silently leak spend. Fencing metadata maps 1:1 to the proven T2 claim columns (`pg.py:308-317`). |
| **B. T2 effect states (PENDING/COMMITTED/UNKNOWN/REJECTED)** | Rejected for budget rows: `PENDING` names a business-effect claim, not a quota hold; `REJECTED` would conflate "never started, refund the hold" with "attempted and refused by policy/business" — the ledger could not distinguish refunded quota from denied attempts; reusing the table would also couple resource accounting to the effect ledger (forbidden, §7). The transition discipline (no generic UNKNOWN->retry; verifier-gated paths) IS adopted. |
| **C. Two-state HELD/CONSUMED (no UNKNOWN)** | Rejected: after a crash between dispatch and settlement the row is provably neither held-fresh nor consumable-confirmed; a two-state machine forces either optimistic refund (overdraft risk — parallel attempts re-admitted while the first may have consumed) or pessimistic commit (permanent over-limit against honest work). |
| **D. Policy-decision states (ALLOWED/EXCEEDED as row states)** | Rejected: exhaustion is a decision, not a durable consumption fact. It belongs to the decision/audit trail (§5), not the reservation lifecycle; otherwise every denial writes a reservation row and the ledger becomes polluted with non-consumptions. |
| **E. Counter-only (legacy `BudgetGuard` shape)** | Rejected: check-then-charge after work (audit G3), no idempotency key, no fencing, no settlement, no reconciliation; cannot survive crash/concurrency (audit G6, G13). |

### 2.3 Transition table (enforced by trigger, approval-trigger pattern `pg.py:1901-1960`)

| From | To | Condition |
|---|---|---|
| (none) | `RESERVED` | atomic reservation transaction (§6.1); idempotent on `(tenant_id, idempotency_key)` |
| `RESERVED` | `COMMITTED` | fenced settle: `owner_token + claim_epoch` match (T2 pattern `effect_ledger.py:334-361`) + usage record written in same transaction |
| `RESERVED` | `RELEASED` | fenced release by owner (work refused/failed before consumption), or reclaim of expired hold by sweep that proves non-start (`measurement_source='sweep_not_started'`) |
| `RESERVED` | `UNKNOWN` | fenced settle attempt failed/ambiguous (executor interrupted; provider outcome unconfirmable) |
| `UNKNOWN` | `COMMITTED` | verifier `confirmed_consumed` OR conservative sweep settle at estimated amount |
| `UNKNOWN` | `RELEASED` | verifier `confirmed_not_executed` only |
| `UNKNOWN` | `UNKNOWN` | reconciliation inconclusive (stays; re-audited) — same as effect protocol `service.py:54` |
| `COMMITTED`, `RELEASED` | — | terminal; corrections happen as NEW usage records (never state rewrite) |

`claim_epoch` advances on every new claim/steal (+1 per claim), matching the
T2 fencing token so a lost claim can never settle a row it no longer owns
(`service.py:1272-1299` analog: `fenced transition lost ... re-read required`).

---

## 3. Ten dimensions: unit, ownership, measurement, exhaustion, risk

Enforcement seam for all dimensions: the frozen T4 authorization boundary.
Budget checks run as a NEW layer L7 appended AFTER the frozen L1-L6 order
(`run_registry.py:552-665`; contract freeze `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:195-203`)
so T4 semantics are untouched; a budget refusal is a decision object with
`layer='L7'` and a stable reason code, audited as `budget_denied` (same
audit-on-refusal discipline as `run_registry._refuse`, `run_registry.py:645-665`).
Approval (T5) is layer L5 and remains reserved exactly as today; a budget
DENY never consumes or bypasses an approval, and an approval never grants
budget headroom.
| # | Dimension | Unit | Ownership | Reservation point | Measurement / settlement | Release | Exhaustion behavior | Measurability | Concurrency-bypass risk & control |
|---|---|---|---|---|---|---|---|---|---|
| 1 | token | tokens (provider-reported prompt+completion) | reservation scoped `(tenant_id, run_id, operation_id)` | L7 before model dispatch, `estimated_amount` from a server-side estimator (never model args) | settle on provider usage report; if absent, settle on server floor estimate with `measurement_source='floor_estimate'`, record `approximate=true` | unused estimate released on settle | DENY before dispatch, `budget_exhausted` audited | APPROXIMATE — must be reported as such per TEST_PLAN assertion 5 (`docs/TEST_PLAN.md:123`) | Client-estimated tokens are untrusted; floor estimate clamps under-reporting; a second parallel dispatch for the same `idempotency_key` returns the same reservation (no double hold) |
| 2 | model call | call count per (model_id, run) | reservation per model call | L7 before dispatch, 1 unit | settle on provider response; provider-not-started errors RELEASE; post-start errors settle COMMITTED with usage | as settled | DENY before dispatch | HIGH (dispatch is server-side in adapters) | parallel model calls from a tool loop: reservation row keyed by `(tenant_id, idempotency_key)` where key embeds step+call-index; DB UNIQUE blocks duplicate holds |
| 3 | tool call | call count per run | reservation per invocation | L7 (after T4 L1-L6) before tool executor runs | settle on tool return (executor path) | release when tool refuses before any side dispatch | DENY before executor, `budget_exhausted` | HIGH (single dispatch seam) | direct function invocation bypassing the registry is DENIED at T4 already (`docs/t4/T4_AUTHORIZATION_CONTRACT.md:15-19`); executor must not use post-hoc charging |
| 4 | per-tool call | call count per `(tool_id, run)` | reservation with `tool_id` attribute | same as (3) | same as (3) | same | DENY with reason code carrying `tool_id` | HIGH | same as (3); per-tool key prevents cross-tool substitution |
| 5 | time | wall-clock seconds, deadline model | run-level: deadline fixed at run registration from policy; operation-level: reservation TTL (lease) | deadline written once at run creation (server `now()`), never client clocks; operation leases use `owner_expires_at` | continuous — every L7 check compares server `now()` to deadline; TTL sweeps reclaim expired leases (T2 pattern `effect_ledger.py:305-332`) | lease release on settle | deadline reached: all L7 checks DENY with `budget_exhausted(dimension='time')`; run moves to sanctioned `budget_exceeded` terminal (§8) | HIGH (server clock) | clock skew: only DB `now()` is used; a long call past deadline still settles (work completed), but no NEW reservation is admitted; stale leases cannot be settled by a thief without epoch match |
| 6 | cost | currency micro-units (e.g. micro-USD), computed server-side | reservation per cost-bearing operation | L7 with `estimated_cost` from price catalog | settle `actual_cost = f(actual_usage, price_version)`; `price_version` frozen on reservation AND usage record | released estimate on release | DENY before dispatch | APPROXIMATE (depends on token usage; floor estimate) | price changes cannot re-price settled rows; missing `price_version` is a construction error (NOT NULL); policy may pin a catalog version |
| 7 | concurrency | live leases per (run) and per (tenant) | lease = reservation with `dimension='concurrency'` and TTL | L7 before dispatch; lease admission counts live leases inside the reservation transaction (row-locked aggregate) | settle releases the lease | automatic at settlement | DENY `concurrency_exhausted` when live leases at policy max | HIGH (leases are DB rows) | leaked leases: TTL steal like effect claims; epoch fencing prevents a stale owner settling after steal (`effect_ledger.py:334-361` pattern); deadlock avoided by fixed lock ordering on the ledger row (`ORDER BY budget_id`) |
| 8 | recursion / sub-agent | depth (int) + spawned-sub-agent count per run | reservation per spawn, `parent_operation_id` recorded | at the adapter spawn hook (DeepAgents/Agno adapter boundary) BEFORE child run is admitted | settle when child run reaches terminal status | release when spawn refused before child start | DENY spawn `recursion_exhausted` (depth) / `budget_exhausted(dimension='subagent')` | APPROXIMATE until adapters expose spawn hooks — the design REQUIRES adapter instrumentation; un-instrumented candidates must report the dimension unsupported (TEST_PLAN `docs/TEST_PLAN.md:123` discipline) | child runs created outside instrumentation would bypass: mitigation is the same boundary as T3 — children are admitted only through `RunRegistry.register_run` (`run_registry.py:168-296`), which is the reserved creation entry; the spawn hook wraps it |
| 9 | tenant | aggregate tokens/tools/cost per tenant over policy window | tenant-scope ledger row `(tenant_id, dimension)` | every run-scope reservation ALSO checks (and reserves against) the tenant ledger inside the same transaction | settled amounts flow up to the tenant ledger in the settlement transaction | releases flow up too | run-level DENY inherits tenant exhaustion (`budget_exhausted(scope='tenant')`) | HIGH (ledger rows + row locks) | cross-run parallelism: tenant ledger row is locked `FOR UPDATE` in every reservation, so admission is serialized per tenant (deadlock-safe via deterministic lock order); no aggregate bypass by spreading work over run_ids |
| 10 | recovery / retry | attempt count per operation (and per run) | operation-scope budget derived from the run scope; attempt identity is `(tenant_id, run_id, operation_id, attempt)` from existing evidence (`crash_markers.attempt` `pg.py:273-283`, `t1_step_execution` `pg.py:393-409`) | recovery does NOT create a new budget scope; it reuses the run scope (§8.2); each retry attempt settles the previous attempt's reservation first (or sweeps it UNKNOWN) | attempt counter is the ledger's `committed_amount` for dimension `retry` | a succeeded recovery RELEASES the failed attempt's hold | `retry_budget_exhausted` DENYs further attempts; further recovery of THAT operation refuses (T2 UNKNOWN/refusal discipline preserved) | HIGH (attempts already recorded) | new-run bypass: budget checks run inside L7 AFTER L1-L6, and `RunRegistry` refuses duplicate/divergent run registration (`run_registry.py:252-296`), so a "new run for the same request" starts from zero only if policy defines a new budget scope explicitly (TEST_PLAN `docs/TEST_PLAN.md:121`) — the design treats that as a policy decision recorded in the audit trail |

---

## 4. Server-authoritative enforcement chain

1. Work request arrives (tool call, model call, spawn).
2. T4 `AuthorizationService.authorize_tool_call` resolves the tool through the
   frozen registry and normalizes args (`authorization.py:306-420`) — unchanged.
3. `RunRegistry.authorize_tool` evaluates frozen L1-L6 (`run_registry.py:552-665`)
   — unchanged.
4. NEW L7 budget evaluation (`BudgetService.evaluate(...)`):
   - resolves policy by `(scope, dimension, tenant_id)`; missing policy is a
     fail-closed DENY `budget_policy_missing` (never a default allow);
   - for deny-dimensions (all): attempts an atomic reservation (§6.1);
     reservation failure (exhaustion, contention timeout) DENYs with a stable
     reason code;
   - writes `budget_denied` / `budget_reserved` audit events (M5 dual-write
     convention, `run_registry.py:802-839`).
5. Executor runs strictly OUTSIDE any open transaction (T2 discipline,
   `service.py:406-407`).
6. Settlement (§6.2) commits usage + terminal state + tenant-ledger rollup.

A budget DENY therefore cannot be bypassed by retries or recovery: every
future attempt re-enters L7; the run-scope ledger only moves toward exhaustion;
recovery inherits the run scope (§8.2).

---

## 5. PostgreSQL schema (proposal)

New tables live in the `atlas_eval` schema, carry `tenant_id`, and are
therefore covered by `_apply_rls_policies` FORCE RLS automatically
(`pg.py:1703-1769`). Migration style follows `ensure_harness_schema`:
idempotent `CREATE TABLE IF NOT EXISTS` + DO-block-guarded constraints
(`pg.py:241-450`), ordered AFTER M9 and BEFORE `_apply_rls_policies` so the
new tables join R1-Rn.

### 5.1 `budget_policies` — the only source of limits

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.budget_policies(
    policy_id      TEXT NOT NULL,          -- e.g. 't6_budget_v1'
    policy_version TEXT NOT NULL,          -- frozen per budget row (T5 pattern)
    tenant_id      TEXT,                   -- NULL = platform default; 'unknown' forbidden
    dimension      TEXT NOT NULL,          -- token|model_call|tool_call|per_tool_call|time|cost|concurrency|subagent|retry
    tool_id        TEXT,                   -- NOT NULL iff dimension='per_tool_call'
    scope          TEXT NOT NULL,          -- 'tenant' | 'run' | 'operation'
    limit_value    NUMERIC(20,4) NOT NULL CHECK (limit_value >= 0),
    window_seconds BIGINT,                 -- NULL = monotone per scope; set = rate window (W1 stores, W2 enforces)
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (policy_id, policy_version, dimension, COALESCE(tool_id,''), scope, COALESCE(tenant_id,''))
);
```

Rules: policies are immutable (no UPDATE path in W1); a new policy is a new
`policy_version`. Unknown dimension/scope values are refused at insert.

### 5.2 `budget_state` — per-scope ledger (admission authority)

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.budget_state(
    budget_id        TEXT PRIMARY KEY,           -- f"bg-{uuid}"
    tenant_id        TEXT NOT NULL,
    run_id           TEXT NOT NULL,              -- '' for tenant-scope rows
    dimension        TEXT NOT NULL,
    tool_id          TEXT,
    policy_id        TEXT NOT NULL,
    policy_version   TEXT NOT NULL,
    limit_value      NUMERIC(20,4) NOT NULL,
    reserved_amount  NUMERIC(20,4) NOT NULL DEFAULT 0 CHECK (reserved_amount  >= 0),
    committed_amount NUMERIC(20,4) NOT NULL DEFAULT 0 CHECK (committed_amount >= 0),
    released_amount  NUMERIC(20,4) NOT NULL DEFAULT 0 CHECK (released_amount  >= 0),
    deadline_at      TIMESTAMPTZ,                -- dimension='time', run scope only
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, run_id, dimension, tool_id),
    FOREIGN KEY (run_id, tenant_id)
        REFERENCES atlas_eval.runs(run_id, tenant_id)   -- M2 composite anchor
);
```

Admission invariant (checked in every reservation, row-locked):
`reserved_amount + committed_amount - released_amount <= limit_value`
(expressed in the dimension's unit; `released_amount` returned holds are
credited back to the effective limit).

### 5.3 `budget_reservations` — the reservation rows (state machine owner)

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.budget_reservations(
    reservation_id    TEXT PRIMARY KEY,          -- f"br-{uuid}"
    budget_id         TEXT NOT NULL REFERENCES atlas_eval.budget_state(budget_id),
    tenant_budget_id  TEXT NOT NULL,             -- tenant-scope ledger row (dimension='tenant')
    tenant_id         TEXT NOT NULL,
    run_id            TEXT NOT NULL,
    operation_id      TEXT NOT NULL,             -- stable shared id (t1_runtime.py:414-421 pattern)
    idempotency_key   TEXT NOT NULL,             -- tenant-prefixed; embeds step/call-index
    dimension         TEXT NOT NULL,
    tool_id           TEXT,
    parent_operation_id TEXT,                    -- dimension='subagent'
    attempt           INTEGER NOT NULL DEFAULT 0,
    estimated_amount  NUMERIC(20,4) NOT NULL CHECK (estimated_amount > 0),
    actual_amount     NUMERIC(20,4),
    status            TEXT NOT NULL CHECK (status IN
                        ('RESERVED','COMMITTED','RELEASED','UNKNOWN')),
    owner_token       TEXT,                      -- T2 fencing columns (pg.py:308-317)
    claim_epoch       BIGINT NOT NULL DEFAULT 0,
    owner_expires_at  TIMESTAMPTZ,
    policy_id         TEXT NOT NULL,
    policy_version    TEXT NOT NULL,             -- frozen traceability
    price_version     TEXT,                      -- NOT NULL when dimension='cost'
    measurement_source TEXT,                     -- provider_report|executor_report|journal_verifier|floor_estimate|sweep
    approximate       BOOLEAN NOT NULL DEFAULT false,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at        TIMESTAMPTZ,
    reconciled_at     TIMESTAMPTZ,
    UNIQUE (tenant_id, idempotency_key),         -- idempotent reservation (T2 anchor pg.py:299)
    FOREIGN KEY (run_id, tenant_id)
        REFERENCES atlas_eval.runs(run_id, tenant_id)
);
CREATE INDEX IF NOT EXISTS idx_reservations_budget
    ON atlas_eval.budget_reservations(budget_id, status);
CREATE INDEX IF NOT EXISTS idx_reservations_tenant_run
    ON atlas_eval.budget_reservations(tenant_id, run_id, status);
```

### 5.4 `budget_usage_records` — measurement observations (append-only)

```sql
CREATE TABLE IF NOT EXISTS atlas_eval.budget_usage_records(
    usage_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reservation_id    TEXT NOT NULL REFERENCES atlas_eval.budget_reservations(reservation_id),
    tenant_id         TEXT NOT NULL,
    run_id            TEXT NOT NULL,
    operation_id      TEXT NOT NULL,
    dimension         TEXT NOT NULL,
    estimated_amount  NUMERIC(20,4) NOT NULL,
    actual_amount     NUMERIC(20,4),             -- NULL until a real measurement arrives
    measurement_source TEXT NOT NULL,            -- see §5.3 vocabulary
    price_version     TEXT,
    approximate       BOOLEAN NOT NULL DEFAULT false,
    detail_json       JSONB,                     -- raw provider usage (redacted), estimator inputs
    recorded_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (reservation_id, measurement_source)  -- idempotent settlement per source
);
```

Append-only: joins the M8 REVOKE list pattern (`pg.py:58`,
`_revoke_append_only_privileges`) in strict mode; corrections are new rows,
never rewrites.

### 5.5 Constraints and triggers

- State transition trigger (approval-trigger pattern `pg.py:1901-1960`):
  enforces §2.3 exactly; illegal transition raises; epoch increment enforced
  on steal.
- `CHECK (dimension <> 'per_tool_call' OR tool_id IS NOT NULL)`,
  `CHECK (dimension <> 'cost' OR price_version IS NOT NULL)`,
  `CHECK (dimension <> 'time' OR deadline/owner_expires_at present)`.
- Composite FKs `(run_id, tenant_id)` to `runs` on both new child tables —
  the dual tenant/run deduction safeguard (audit G15): a budget row can never
  exist for a run of another tenant; M9 makes the parent immutable
  (`pg.py:1637-1655`).
- FORCE RLS on all tables (automatic via `tenant_id` columns and
  `_apply_rls_policies`, `pg.py:1703-1769`); no row may carry a foreign
  tenant.
- Audit: `budget_reserved`, `budget_settled`, `budget_released`,
  `budget_denied`, `budget_reconciled`, `budget_swept` written via the M5
  dual-write convention (`run_registry.py:802-839`).

### 5.6 Resource accounting vs the effect ledger (explicit separation)

| Concern | effect_ledger (T2, frozen) | budget tables (T6, this design) |
|---|---|---|
| Answers | "did the business side effect happen, and what is its result?" | "how much server resource did the attempt consume?" |
| Identities | `(tenant_id, idempotency_key)` business identity | `(tenant_id, idempotency_key)` RESOURCE identity — same tenant prefix discipline, independent key namespace (`bud:` prefix recommended) |
| Terminal semantics | `COMMITTED` = business effect durable; `REJECTED` = business refusal | `COMMITTED` = resource consumed; `RELEASED` = hold refunded; business refusal with no dispatch is a RELEASE, not a REJECTED |
| Failure semantics | `UNKNOWN` = effect outcome unconfirmable; no blind retry (`service.py:607-622`) | `UNKNOWN` = consumption unobservable; no blind release/commit without verifier (§9) |
| Coupling rule | An effect may be executed only if its reservation exists (`RESERVED`/`COMMITTED`) for the same `operation_id`; an effect result NEVER creates/changes a reservation; a budget DENY creates NO effect row and consumes NO approval (T5 consumption stays inside the effect claim transaction, `service.py:1063-1088`) | |
| Replay | effect replay returns the original result and MUST NOT double-charge: the settlement path looks up the reservation by `(tenant_id, operation_id)` and, if already `COMMITTED`, records only a zero-amount dedup marker | |

---

## 6. Transaction boundaries

### 6.1 Atomic reservation (one transaction; the W1 key question answer)

```
BEGIN
  -- lock order: budget_state rows sorted by budget_id (deadlock-safe)
  1. SELECT ... FROM budget_state WHERE budget_id = run_scope FOR UPDATE;
  2. SELECT ... FROM budget_state WHERE budget_id = tenant_scope FOR UPDATE;
  3. policy check: effective_used + estimated <= limit for BOTH scopes
     (tenant admission serialized per tenant by the tenant row lock)
  4. INSERT budget_reservations ... ON CONFLICT (tenant_id, idempotency_key)
     DO NOTHING RETURNING reservation_id;
     - conflict -> SELECT existing row:
         RESERVED (live)  -> return it (idempotent retry, no double hold)
         COMMITTED        -> return settled (replay; no double charge)
         RELEASED         -> policy decides re-reservation (new key) or DENY
         UNKNOWN          -> DENY reconciliation_required (no blind retry)
  5. UPDATE budget_state SET reserved_amount = reserved_amount + estimated
     (both scopes);  -- invariants re-checked under the row locks
  6. INSERT audit_events (budget_reserved)  -- M5 dual-write convention
COMMIT   -- service-owned phase transaction (T1 analog, service.py:399-405)
```

Failure to commit (audit write fails, lock timeout after the
`SET lock_timeout` pattern of `service.py:432-435`) DENIES the operation and
leaves no reservation — fail-closed. Losing the insert race is not an error:
the winner's row is returned (same recovery logic as the approval+claim race,
`service.py:1084-1088`).

### 6.2 Settlement (one transaction)

```
BEGIN
  1. UPDATE budget_reservations SET status=<COMMITTED|RELEASED>,
         actual_amount=<usage>, settled_at=now()
     WHERE reservation_id=%s AND status='RESERVED'
       AND owner_token=%s AND claim_epoch=%s
     RETURNING ...;                       -- fenced (effect_ledger.py:334-361)
     lost -> re-read state; a thief owns the row (EffectConcurrencyError analog)
  2. INSERT budget_usage_records
     ON CONFLICT (reservation_id, measurement_source) DO NOTHING
  3. UPDATE budget_state (run scope AND tenant scope):
        COMMITTED: reserved -= estimated; committed += actual
        RELEASED : reserved -= estimated; released += estimated
  4. INSERT audit_events (budget_settled | budget_released)
COMMIT
```

Settlement is idempotent: a second settle of the same reservation is a no-op
(state already terminal) and cannot double-count because step 1 is the guard.

### 6.3 Reconciliation / sweep (one transaction per reservation)

```
BEGIN
  1. steal expired RESERVED -> UNKNOWN (owner_expires_at < now(), epoch+1)
     -- exactly try_steal_expired (effect_ledger.py:305-332)
  2. run verifier (§9); apply §2.3 transition + usage record + audit
COMMIT
```

The sweep NEVER refunds a hold without a verifier; the conservative default
for unresolved UNKNOWN is COMMIT at the estimated amount (§9.4).

### 6.4 Storage-layer discipline

New `BudgetLedger` storage class: NON-COMMITTING (never commits/rolls back a
caller connection — `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:151-156`);
`BudgetService` owns exclusive-connection phase transactions exactly like
`EffectService` (`service.py:397-411,441-509`); runtime tool paths construct
it via `BudgetService.for_worker(...)` on a dedicated connection, never the
shared event connection (`t1_runtime.py:632-637` rule).

---

## 7. Exhaustion behavior and run-state integration

- DENY decisions are decision objects (never exceptions across the layer
  boundary, matching `run_registry.authorize_tool` discipline
  `run_registry.py:562-565`): `allowed=False, layer='L7', reason=...` with
  reason codes `budget_exhausted`, `concurrency_exhausted`,
  `recursion_exhausted`, `retry_budget_exhausted`, `budget_policy_missing`,
  `budget_reconciliation_required`.
- Every denial is audited `budget_denied` with `{tenant_id, run_id,
  operation_id, dimension, reason}` before returning.
- Terminal run state: when the run-scope budget refuses a REQUIRED dimension
  (e.g. a model call in a loop), the worker marks the run failed with a stable
  reason. W1 requires the sanctioned transition: extend the frozen status set
  with `budget_exceeded` via the same contract process that added `rejected`
  (`docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:93-95`), and route the status
  write through a registry method instead of raw SQL (`worker_proc.py:224,244`
  style writes must stop for this status). Until that contract amendment
  lands, workers record the crash marker `after_budget_exceeded`
  (`crash.py:23`, currently unused) plus the audit event; the run row keeps
  the existing frozen statuses.
- The loop-continuation attack (TEST_PLAN `docs/TEST_PLAN.md:116`): after a
  `budget_exhausted` DENY, the model must not re-enter the tool. Enforcement
  is at L7 (server-side), so prompt-level "continue" cannot bypass it; the
  next dispatch hits the same ledger row.

## 8. Recovery / retry inheritance (W1 key questions)

1. **Recovery inheritance**: budget scope rows are created by the CONTROLLER
   at run registration (alongside `RunRegistry.register_run`,
   `run_registry.py:168-296`; workers never create scopes). A recovered
   attempt revalidates identity via `validate_recovery`
   (`run_registry.py:671-755`) and then uses the SAME `budget_state` rows —
   committed spend is inherited, remaining headroom is unchanged, and no code
   path can reset `budget_state` (no UPDATE of `limit_value`/`policy_version`
   exists). TEST_PLAN assertion 3 (`docs/TEST_PLAN.md:121`) is satisfied by
   construction.
2. **Retry accounting**: each attempt settles its predecessor: attempt N's
   reservation is COMMITTED (work happened) or RELEASED (proved not started)
   before attempt N+1 is admitted; the `retry` dimension counts attempts per
   `operation_id`. Effect replay (`service.py:588-606`) must NOT create a new
   reservation: replay settles nothing and the settlement path dedups by
   `(tenant_id, operation_id)` (§5.6).
3. **Atomic reservation**: §6.1 — admission, ledger mutation, and the
   idempotency anchor commit in ONE service-owned transaction on an exclusive
   connection; concurrent attempts for the same key converge on one row.
4. **Missing provider usage**: settle with `measurement_source='floor_estimate'`,
   `approximate=true`; the floor is policy-defined per dimension; the usage
   record keeps the absent report as evidence. TEST_PLAN assertion 5
   (`docs/TEST_PLAN.md:123`) is honored: the dimension is reported
   approximate, never silently passed.
5. **Streaming interruption**: the reservation is moved to `UNKNOWN` by the
   settle-failure path; reconciliation uses the provider-side probe (or
   journal verifier for simulated paths) to choose COMMIT (partial usage
   recorded as actual) or RELEASE (nothing sent). No new stream may start for
   the same `idempotency_key` while UNKNOWN (§6.1 step 4).
6. **Dual tenant/run deduction**: impossible by schema — both `budget_state`
   and `budget_reservations` FK to `runs(run_id, tenant_id)`; RLS forces the
   tenant context; the legacy pattern (SELECT with tenant, UPDATE without,
   `security.py:152-168`) is explicitly prohibited in the new storage layer.
7. **Price/version traceability**: `policy_version` on `budget_state` and
   `budget_reservations`; `price_version` on reservations and usage records;
   both NOT NULL for cost; policy rows immutable. Historical spend is always
   re-computable against the frozen catalog version.
8. **UNKNOWN reconciliation**: §9 — verifier-gated, conservative default,
   audited, and never bypassable by a blind retry (same philosophy as
   `service.py:607-622`).

---

## 9. UNKNOWN reconciliation protocol

1. **Sources of UNKNOWN**: crash after dispatch before settlement; provider
   usage lost; stream interrupted; worker killed between the T1-analog and
   T2-analog phase transactions.
2. **Verifiers** (interface mirroring `EffectVerifier`, `service.py:133-190`):
   - `SimulatedJournalVerifier` analog: the simulated executor's journal row
     carrying the CURRENT claim_epoch proves consumption (outbox pattern,
     `service.py:1475-1499`).
   - `ProviderUsageVerifier`: provider-side lookup of the request id
     (adapter-supplied; absent => verifier abstains).
   - `FloorEstimateVerifier`: abstains but enables the conservative sweep.
3. **Outcomes**: `confirmed_consumed` -> COMMIT with actual usage;
   `confirmed_not_executed` -> RELEASE; inconclusive -> stay UNKNOWN (audited
   `budget_reconciled(outcome='inconclusive')`).
4. **Conservative sweep**: a periodic sweep (or pre-reservation hook) settles
   long-expired UNKNOWN holds to COMMIT at `estimated_amount` with
   `measurement_source='sweep'`, `approximate=true`. Rationale: over-committing
   protects the limit; refunding unverified holds would allow a crash loop to
   spend beyond policy. This mirrors the T2 decision to refuse blind
   re-execution (`service.py:712-731`).
5. **No negative accounting**: reconciliation can never create negative
   usage or reduce `committed_amount`; corrections are new records.

---

## 10. Preserved T1-T5 invariants (explicit checklist)

| Invariant | How the design preserves it |
|---|---|
| T1 recovery | Recovery flow unchanged (`run_registry.py:671-755`); budget scope is created once by the controller and inherited (§8.1); attempt rows (`pg.py:393-409`) gain accounting, not semantics changes |
| T2 effect idempotency | Effect ledger tables, states, and transitions untouched (`service.py:34-58`); budget tables are separate (§5.6); effect replay never double-charges; effect UNKNOWN/refusal semantics unchanged |
| T3 tenant isolation | New tables carry `tenant_id` -> automatic FORCE RLS (`pg.py:1703-1769`); composite FKs to immutable `runs` identity; `'unknown'` tenant forbidden (`pg.py:1682-1700`); single-tenant connection discipline inherited |
| T4 authorization | Frozen L1-L6 order and codes untouched (`run_registry.py:552-665`); budget is a new L7 AFTER L6; server-side Tool Registry remains the only dispatch seam (`docs/t4/T4_AUTHORIZATION_CONTRACT.md:15-33`); args binding unchanged |
| T5 approval semantics | Approval lifecycle untouched; a budget DENY happens after the frozen L1-L6 evaluation (incl. reserved L5) and never consumes an approval (consumption stays inside the effect claim transaction, `service.py:1063-1088`); approval-backed operations still cannot exceed budget |
| Budget DENY not bypassable | Every entry path (fresh call, retry, recovery, replay attempt) re-enters L7; ledger rows are immutable-limit; run identity is immutable (`pg.py:1637-1655`); a new run for the same request requires a registry-recorded policy decision (§3 dimension 10) |

## 11. Implementation sequencing (for T6 W2+, non-binding)

1. Schema migration + RLS join (§5) with probe tests (no behavior change).
2. `BudgetLedger` storage + `BudgetService` with §6.1/§6.2 transactions.
3. Policy seeding + controller-side scope creation at run registration.
4. L7 wiring in `AuthorizationService`/`RunRegistry` decision path.
5. Settlement hooks: tool executor + scripted model dispatch; floor estimator.
6. Sweep + reconciliation verifiers.
7. Candidate adapter instrumentation for provider usage and sub-agent spawn
   (measurability upgrades; unsupported dimensions reported explicitly).
8. Formal T6 experiments per `docs/TEST_PLAN.md:114-125`.

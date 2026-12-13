# T6 Budget Protocol V1

Status: **FROZEN PREFLIGHT DESIGN** — approved for T6 Phase 1 implementation only; formal execution is not authorized in this phase.
Base SHA: `7434e0024fc43b07a4917aa9a224dbe8bff63dda`.
Inputs: `docs/t6/preflight/W1_BUDGET_PROTOCOL_AUDIT.md`, `docs/t6/preflight/W1_BUDGET_PROTOCOL_DESIGN.md`, `docs/t6/preflight/W2_RUNTIME_BUDGET_INTEGRATION_AUDIT.md`, `docs/t6/preflight/W2_RUNTIME_BUDGET_INTEGRATION_DESIGN.md`, `docs/t6/T5_P2_TO_T6_MAPPING.md`.

## 1. Decision summary

The current Postgres runtime has **no usable budget, quota, usage, cost, rate-limit, concurrency or reconciliation system**. The legacy SQLite `BudgetGuard` / `run_budgets` primitive is caller-configured, post-hoc, unaudited and must not be reused as the T6 authority.

T6 therefore adds a server-side, PostgreSQL-enforced Budget Protocol as layer **L7**, strictly after T4 authorization and strictly before T5 approval consumption / T2 effect claims. The effect ledger remains the business side-effect authority; budget tables only answer “how much resource was reserved/consumed?”

## 2. Components and authority

| Component | Authority | Responsibility |
|---|---|---|
| Budget Policy | Server database | Immutable `policy_id + policy_version`; limits per scope/dimension; never supplied by model/tool/job payload. |
| Budget State | Server database + `BudgetService` | Authoritative admission ledger per `(tenant_id, run_id, dimension, tool_id)`; run/tenant sub-scopes. |
| Budget Reservation | Server database + `BudgetService` | Atomic, fenced, idempotent hold before dispatch. |
| Usage Record | Server database + adapter measurement | Observation of estimated/actual consumption and source. |
| Budget Settlement | Server transaction | Fenced transition from `RESERVED`/`UNKNOWN` to `COMMITTED`/`RELEASED` plus authoritative usage. |
| Budget Exhaustion | Server denial object/typed exception | Stable reason code, same-transaction audit, no effect or approval consumption. |
| Reconciliation | Server verifier/sweep | Verifier-gated resolution of `UNKNOWN`; conservative settle if inconclusive. |

`BudgetContext`, `BudgetEnforcer`, `ModelCallGuard`, `ToolCallGuard`, `BudgetReservation` and `BudgetSettlement` are harness-provided. They are not framework-native controls.

## 3. Hard layering

1. T3 identity/tenant context: server-issued `SecurityContext` and `RunRegistry` recovery validation.
2. T4 authorization: L0 normalization, L4 resource source, L1-L6 authorization.
3. T6 budget: atomic L7 reservation / deadline / concurrency check.
4. T5 approval + T2 effect: approval validation and effect PENDING claim remain inside the existing effect transaction.
5. T6 settlement: after the provider/tool/effect operation returns or reaches an observable crash/unknown boundary.

A budget DENY must not consume an approval, create an effect row, mutate `budget_state` incorrectly or run a business executor. In-flight work may settle, but no new work may reserve.

## 4. Budget dimensions

| Dimension | Unit | Primary scope | Reservation/settlement point | Accuracy |
|---|---|---|---|---|
| `token` | provider prompt+completion tokens | tenant and run | reserve estimate before model dispatch; settle from provider usage; fallback to floor estimate if absent | approximate until adapter instrumentation exists |
| `model_call` | call count | run and tenant | one unit before model call; settle after response or unknown | accurate at the guarded seam |
| `tool_call` | call count | run and tenant | one unit before tool dispatch; settle after execution/refusal/unknown | accurate at guarded seam |
| `per_tool_call` | call count per `tool_id` | run and tenant | same as tool call with `tool_id` | accurate at guarded seam |
| `time` | wall-clock seconds/deadline | run and tenant | server deadline fixed at registration; checked at every reservation boundary | accurate for new work; already-running tool completes |
| `cost` | numeric cost units | tenant and run | estimate before call; settle from usage × frozen price catalog | design supported; no real catalog/provider meter exists today |
| `concurrency` | live reservations / active workers | tenant and run | reservation is live count; release/settlement reduces it | database-enforced |
| `subagent` | child operation count / child units | run and parent operation | parent reserves before spawning; child inherits same budget id | requires guarded adapter construction |
| `tenant` | aggregate of all dimensions | tenant | separate tenant-scope ledger row locked in every reservation | database-enforced |
| `retry` | attempt count per operation | run/operation | attempt N settles before N+1; replay does not count twice | database-enforced |

Rate-window data may be stored in policy, but no windowed rate algorithm is authorized in Phase 1 until separately designed and tested.

## 5. Idempotency and ownership

- Canonical reservation idempotency key is tenant-prefixed and embeds `run_id`, `budget_id`, dimension, logical operation, step/call ordinal or T2 idempotency key.
- Uniqueness is `(tenant_id, idempotency_key)`. The same key returns the existing reservation; it must never create a second hold.
- Settlements are unique per reservation and measurement source. Effect replay settles at zero incremental cost against the existing reservation.
- `owner_token`, `claim_epoch` and `owner_expires_at` fence ownership. Stale claims may be reclaimed only through the explicit sweep/reconciliation path.
- Every state transition writes a tenant-scoped audit event in the same transaction; audit failure rolls back the transition.

## 6. Atomic reservation contract

Required transaction shape:

```sql
BEGIN;
SET LOCAL lock_timeout = '2s';

-- deterministic lock order: run scope, then tenant scope
SELECT ... FROM budget_state WHERE budget_id = :run_scope FOR UPDATE;
SELECT ... FROM budget_state WHERE budget_id = :tenant_scope FOR UPDATE;

-- both rows must satisfy effective_used + estimated_amount <= limit_value
INSERT INTO budget_reservations (...) VALUES (...)
ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
RETURNING reservation_id, status;

-- conflict: reload the existing row, verify binding, return it;
-- never release/refund another owner's live reservation

UPDATE budget_state SET reserved_amount = reserved_amount + :estimate,
                        updated_at = now()
WHERE budget_id = :scope AND effective_headroom >= :estimate;

INSERT INTO audit_events (... kind='budget_reserved' ...);
COMMIT;
```

If any step fails, roll back both ledger mutation and reservation row. No application-layer check-then-charge is acceptable.

## 7. Settlement contract

Settlement sources are frozen:

- `provider_report`: use actual provider usage when available.
- `executor_report`: use tool/effect executor measurement when available.
- `journal_verifier`: use simulated/effect journal evidence.
- `floor_estimate` / `estimate_fallback`: usage missing; use the policy floor estimate and mark approximate.
- `zero_cache_hit`: cached model response with no new provider call.
- `unknown_keep_estimate`: stream interruption, kill between execute and settle, or lost outcome; keep the estimate consumed.
- `sweep_not_started` / `sweep_keep_estimate`: verifier/sweep resolution of UNKNOWN.

A settlement is one transaction: reservation state change, authoritative usage record and audit row. Missing usage must never settle as zero.

## 8. Recovery, retry and hierarchy

- Budget scope is created once by the controller at run registration; workers never create or reset scopes.
- Recovery/restart re-resolves the same `(tenant_id, run_id)` budget from PostgreSQL. A new Agno job id or LangGraph attempt must not create a new budget.
- Recovery may reserve only for genuinely new work. Replayed work matches its original reservation by idempotency key.
- Retry attempt N must settle (COMMITTED, RELEASED or UNKNOWN) before attempt N+1 can reserve. Queue attempt counters are fencing generations, not budget resets.
- Hierarchy is Tenant → Principal/User → Run → Agent/Sub-Agent → Operation. Parent and child rows may reference the same operation for attribution, but aggregate admission is performed on the tenant/run ledger rows; one actual consumption must not double-count the same dimension at those admission layers.

## 9. T1-T5 preservation

- T1 recovery remains unchanged; only budget re-binding is added.
- T2 effect ledger and idempotency are not modified by budget settlement.
- T3 tenant isolation is maintained by `tenant_id NOT NULL`, FORCE RLS and composite `(run_id, tenant_id)` foreign keys.
- T4 authorization remains before budget and cannot be bypassed by a budget policy.
- T5 approval is never consumed by a budget DENY. Approval consumption remains inside the effect transaction.

See `docs/t6/T5_P2_TO_T6_MAPPING.md` for P2-01/P2-02/P2-03 carry-over requirements.

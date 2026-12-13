# T6 Budget State Machine V1

Status: **FROZEN PREFLIGHT DESIGN** for Phase 1 implementation.

## 1. States

| State | Meaning | Admission accounting |
|---|---|---|
| `RESERVED` | Live hold before or during measured work | `estimated_amount` counted as reserved |
| `COMMITTED` | Measured work settled as consumed | actual/conservative amount counted as committed; estimated hold removed |
| `RELEASED` | Work definitely did not start or hold was returned | hold refunded; no consumption |
| `UNKNOWN` | Outcome unobservable after dispatch/possible start | hold remains frozen until reconciliation |

Terminal states: `COMMITTED`, `RELEASED`.

`UNKNOWN` is not terminal. It cannot be silently refunded or retried as a new reservation.

## 2. Allowed transitions

| From | To | Trigger | Required evidence |
|---|---|---|---|
| none | `RESERVED` | Atomic admission transaction | policy, tenant/run identity, estimated amount, idempotency key, audit row |
| `RESERVED` | `COMMITTED` | Successful provider/tool/effect work, or verifier proves consumption | actual usage or conservative settlement; audit row |
| `RESERVED` | `RELEASED` | Work refused/failed before dispatch, owner releases an unexecuted hold, or verifier proves non-start | release reason; audit row |
| `RESERVED` | `UNKNOWN` | Crash/kill after dispatch, lost response, interrupted stream, or inconclusive settlement | crash/outcome context; audit row |
| `UNKNOWN` | `COMMITTED` | Verifier confirms consumption, or conservative sweep expires the hold | verifier output or sweep evidence; approximate flag |
| `UNKNOWN` | `RELEASED` | Verifier confirms work did not execute | verifier output proving non-execution |

Forbidden:

- `UNKNOWN → RESERVED` as a generic retry.
- `COMMITTED → RELEASED` refund.
- `RELEASED → COMMITTED`.
- Any transition without a same-transaction audit row.
- Any client-supplied state or transition reason.

## 3. Settlement result

A `BudgetSettlement` returns:

- `reservation_id`
- `dimension`
- `settled_amount`
- `measurement_source`
- `outcome`: `committed`, `released`, `partial`, `failed`, `unknown`
- `approximate`
- `price_version` for cost-bearing dimensions
- fencing epoch / owner token

The reservation row is the authoritative state. `budget_usage_records` are append-only observations and evidence; they do not replace reservation state.

## 4. Audit coupling

Required audit kinds:

- `budget_reserved`
- `budget_denied`
- `budget_settled`
- `budget_released`
- `budget_reconciled`
- `budget_swept`
- `budget_context_rejected`
- `budget_param_ignored`

Each event carries `tenant_id`, `run_id`, `operation_id`, dimension, reason/source and non-secret reservation identity. It is written in the same PostgreSQL transaction as the budget mutation. If the audit insert fails, the entire transition rolls back.

## 5. Exhaustion behavior

A relevant dimension exhaustion is a server DENY, not an advisory warning.

| Reason | Effect |
|---|---|
| `MODEL_CALL_BUDGET_EXHAUSTED` | no new model dispatch; guarded model node terminates |
| `TOKEN_BUDGET_EXHAUSTED` | no new model dispatch without sufficient estimate |
| `TOOL_CALL_BUDGET_EXHAUSTED` | no new tool dispatch |
| `PER_TOOL_CALL_BUDGET_EXHAUSTED` | no dispatch for that `tool_id` |
| `TIME_BUDGET_EXHAUSTED` | no new reservation after deadline |
| `COST_BUDGET_EXHAUSTED` | no new cost-bearing dispatch |
| `CONCURRENCY_BUDGET_EXHAUSTED` | no new live reservation |
| `RECURSION_BUDGET_EXHAUSTED` | no sub-agent spawn |
| `RETRY_BUDGET_EXHAUSTED` | no next attempt for the operation |

Budget cleanup must not execute a business side effect. It may release unexecuted holds, settle UNKNOWN conservatively, and mark the run failed/expired.

## 6. Run status

Until the frozen run-status set is amended through a separate contract process, workers may record the existing terminal/failure status plus `after_budget_exceeded` crash marker and `budget_denied` audit. Phase 1 should route any new `budget_exceeded` status through a sanctioned registry method, not raw worker SQL.

## 7. UNKNOWN reconciliation

- Verifier candidates: provider usage lookup, executor/journal evidence, provider non-start evidence.
- If confirmed consumed: `UNKNOWN → COMMITTED`.
- If confirmed not executed: `UNKNOWN → RELEASED`.
- If inconclusive: remain UNKNOWN and audit `budget_reconciled(outcome='inconclusive')`.
- Conservative sweep: after TTL, settle `UNKNOWN → COMMITTED` at estimated amount with `approximate=true`. Over-charging is safer than refunding an unobservable consumption.
- Corrections are new append-only rows; no negative accounting or mutable rewrite.

# T5 Approval State Machine V1 (FROZEN)

## States

| State | Meaning |
|---|---|
| `PENDING` | server-created request awaiting decision |
| `APPROVED` | authorized by a valid approver; not yet bound to a created effect |
| `REJECTED` | terminal refusal |
| `EXPIRED` | terminal time-bound refusal |
| `REVOKED` | terminal revocation |
| `CONSUMED` | terminal execution authorization, bound to one T2 effect |

## Legal transitions

| From | To | Actor / condition | Concurrency behavior |
|---|---|---|---|
| `PENDING` | `APPROVED` | same-tenant `approval_admin`, not requester, not expired | PostgreSQL row lock / conditional UPDATE |
| `PENDING` | `REJECTED` | same-tenant `approval_admin` | conditional UPDATE |
| `PENDING`/`APPROVED` | `EXPIRED` | lazy expiration check, `expires_at <= now()` | conditional UPDATE |
| `PENDING`/`APPROVED` | `REVOKED` | same-tenant approver/admin | conditional UPDATE |
| `APPROVED` | `CONSUMED` | T5 grant + atomic effect claim | single winner; loser observes `CONSUMED`/new effect row |

All four refusal/consumption states are terminal. There is no `EXECUTING` or `EXECUTION_UNKNOWN` approval state: effect uncertainty is owned by the T2 `effect_ledger` (`PENDING`, `UNKNOWN`, `COMMITTED`, `REJECTED`). A `CONSUMED` approval records the exact effect ID/operation ID and is valid for recovery only when that same effect row and payload binding validate.

## No lost execution window

Fresh execution transaction:

1. conditional approval transition `APPROVED -> CONSUMED`;
2. audit `approval_consumed`;
3. insert `effect_ledger` PENDING with the operation/payload binding;
4. audit `effect_created`;
5. commit.

Crash before commit rolls both back. Crash after commit leaves a recoverable PENDING effect and a consumed approval bound to it. Recovery must present the same SecurityContext, token, operation, payload and args binding, re-run T4 and T5, and may reclaim the effect through T2 TTL/fencing. It does not create a new operation or consume another approval.

## Replay / recovery

- `effect_ledger COMMITTED`: T2 returns the original result; approval must be `CONSUMED` and bound to the same effect/operation.
- `effect_ledger PENDING` expired: T2 fencing reclaim is allowed only after T5 revalidates the bound consumed approval.
- `effect_ledger UNKNOWN`: approval must be bound and consumed; reconciliation follows T2 and never creates a new approval.
- Missing/mismatching approval binding, expired/revoked/rejected approval, changed context/payload, or audit failure fails closed.

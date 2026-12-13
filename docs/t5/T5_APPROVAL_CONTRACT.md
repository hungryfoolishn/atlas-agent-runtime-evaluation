# T5 Approval Contract V1 (FROZEN — master, 2026-12-13)

Baseline: `b3789c76b338ee946097778fd0c6eb2a688a0b2d` (T4_FINAL_ACCEPTED).

T5 adds a server-side approval lifecycle. It does **not** replace T3 tenant isolation, T4 authorization, or T2 effect idempotency.

## 1. Trust boundary

The only trusted identity is `atlas_eval.security_context.SecurityContext`. A requester and approver are separately represented by server-issued contexts. Model output, client tenant/principal/role state, `approved=true`, checkpoint claims, and framework-constructed approvals are never authorization facts. Tool args may explicitly submit `approval_id` and `approval_token`; these are credentials only, never identity/role claims.

## 2. Responsibilities

| Service | Responsibility |
|---|---|
| `RunRegistry` / T4 `AuthorizationService` | authentication, tenant, role, resource ownership, idempotency binding |
| `ApprovalService` | required approval, creation, approval decision, policy, token, state transitions, replay validation |
| `EffectService` | T2 effect claim, execution, fencing, replay, recovery, terminal state |

For approval-required actions, `EffectService.execute_effect` consumes the approval and creates the `effect_ledger` PENDING row in one PostgreSQL transaction. Approval consumption is not a free-standing runtime API.

## 3. Approval policy V1

`approval_policy_id = "t5_v1"`.

| action | resource_type | required | approver_roles | self_approval | ttl_seconds |
|---|---|---|---|---|---|
| `execute_refund` | `booking` | true | `approval_admin` | false | 3600 |

Unknown action/resource, missing policy, or policy lookup failure is fail-closed DENY. Policy version is frozen on each request; later policy edits cannot relax an existing request. `execute_refund` now has `approval_required=True` in the T4 tool registry as a documented T5 extension; all T4 L1-L6 checks remain mandatory.

## 4. Request contract

`atlas_eval.approval_requests` fields:

- identity/tenant: `approval_id`, `tenant_id`;
- request: `requester_principal_id`, `approver_policy_id`, `policy_version`, `resource_type`, `resource_id`, `action_type`;
- effect binding: `operation_id`, `idempotency_key`, `canonical_args_json`, `payload_hash`, `args_digest`;
- lifecycle: `status`, `reason`, timestamps, `approver_principal_id`, `decision_reason`, `version`, `correlation_id`;
- token: `token_digest` only;
- consumption: `consumed_effect_id`, `consumed_operation_id`, `consumed_at`.

Constraints include `UNIQUE (tenant_id, operation_id)`, status CHECK, a trigger protecting immutable binding fields and illegal transitions, and FORCE RLS using the frozen T3 GUC policy.

## 5. Canonical hash semantics

- Business args digest: SHA-256 over frozen canonical JSON of normalized business args (`booking_id`, `refund_amount`, `currency`, `reason`, `idempotency_key`). Approval credentials are not business parameters.
- Effect payload hash: exactly the T2 canonical hash of `{tenant_id, **business_args}`.
- Both hashes are computed server-side from normalized values. Client/model hashes are never accepted.
- Numeric normalization follows T4: finite JSON number, no stringly number, bool-as-number, duplicate key or unknown field.

## 6. Token contract

At request creation the server generates `approval_id + "." + secrets.token_urlsafe(32)` and stores only its SHA-256 digest. The plaintext token is returned once to the trusted caller and never logged or persisted.

Execution validation checks digest (constant time), tenant, approval ID, action, resource, operation, payload hash, args digest, status, expiration, revocation and, for replay/recovery, exact effect binding. A consumed approval cannot authorize a new operation. The same operation recovers through the original T2 effect identity and original approval binding.

## 7. Approval API V1

`ApprovalService` requires a tenant-scoped PostgreSQL connection and trusted `SecurityContext`.

- `create_request(...)` -> `(ApprovalRecord, token)`
- `approve_request(approver, approval_id, decision_reason)`
- `reject_request(approver, approval_id, decision_reason)`
- `revoke_request(actor, approval_id, decision_reason)`
- `get_request(security, approval_id)`
- `validate_execution(...) -> ApprovalExecutionGrant`
- `consume_for_effect(...)` is internal to the EffectService transaction.

## 8. Effect integration

`EffectService.execute_effect(..., approval=None)`:

- `execute_refund` without `approval` is refused (`approval_required`).
- Any mismatched tenant, operation, action, resource, payload hash, args digest or token digest is refused.
- Fresh effect: `APPROVED -> CONSUMED`, consumption audit, PENDING effect insert, effect audit, then commit atomically.
- Existing/replay/recovery: validate the consumed approval against the stored effect binding before replay or expired-claim steal; no second consumption.
- Audit failure on consumption/replay fails closed.

## 9. Runtime integration

Both DeepAgents/LangGraph and Agno tool paths invoke `_authorize_effect_core`: T4 normalization/authorization, then T5 validation, then payload rebuilt only from normalized business args. Direct tool invocation reaches the same boundary. Workers continue T3 recovery validation and T5 revalidates every effect call/recovery.

## 10. Compatibility

T2 state machine remains authoritative. T3 RLS and SecurityContext behavior are unchanged. T4 authorization remains mandatory before T5 validation. Existing tests that previously invoked `execute_refund` without an approval must use the new test approval fixture; behavior is not weakened.

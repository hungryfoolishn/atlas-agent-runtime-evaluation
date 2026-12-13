# T5 Approval Core Report (W1)

**Branch:** `codex/t5-approval-core` (from baseline `8c7e02f`)  
**Scope:** approval core, PostgreSQL lifecycle schema, and T4 registry compatibility only. No runtime/effect integration was changed.

## Implementation

### New approval core
- `src/atlas_eval/approval.py`
  - Frozen `t5_v1`: `execute_refund` / `booking`, approver role `approval_admin`, no self-approval, TTL 3600 seconds. Unknown action/resource and invalid bindings fail closed.
  - `ApprovalError` with frozen reason codes; `ApprovalRecord`, `ApprovalExecutionGrant`, `ApprovalService`, and transaction-internal `ApprovalLedger`.
  - Lifecycle: `create_request`, `approve_request`, `reject_request`, `revoke_request`, `get_request`, lazy expiration, and `validate_execution`.
  - Request creation generates `approval_id + "." + secrets.token_urlsafe(32)` server-side and returns plaintext once. Only the SHA-256 token digest is stored; audits omit credentials.
  - Binding is server-derived: strict T4 business-arg normalization, business `args_digest`, and T2 payload hash `{tenant_id, **business_args}`.
  - Validation checks tenant, requester, action/resource/operation/idempotency binding, payload hash, args digest, canonical args, constant-time token digest, state, expiration/revocation, and replay `expected_effect_id`.
  - `ApprovalLedger.consume_for_effect` performs conditional `APPROVED -> CONSUMED`, records `consumed_effect_id` / `consumed_operation_id`, audits `approval_consumed`, and neither begins nor commits its own transaction. It is not a runtime/tool API.
  - RLS tenant scope is transaction-local and restored; every refusal is fail-closed.

### T4 compatibility
- `src/atlas_eval/authorization.py`
  - `execute_refund` is now `approval_required=True`.
  - Its schema accepts only the additional optional credentials `approval_id` and `approval_token`.
  - Security-adjacent fields remain forbidden. Business args digest excludes approval credentials; both credentials must be supplied together when present.
  - T4 authorization remains mandatory. At this W1 core boundary, an approval-required effect never receives an ALLOW solely because credentials are present; runtime W2 must call T5 validation with the complete server binding. This intentionally avoids a credential-only bypass.

### SecurityContext
- `src/atlas_eval/security_context.py`
  - Added `approval_admin` with permissions `approval:approve` and `approval:revoke`.

### PostgreSQL schema
- `src/atlas_eval/pg.py`
  - Idempotent `approval_requests` migration before RLS reapplication.
  - Columns include identity/tenant, requester, policy/version, resource/action, operation/idempotency, canonical args, payload/args hashes, status/reason, token digest, timestamps, approver/decision fields, version, correlation, and consumption binding.
  - `UNIQUE (tenant_id, operation_id)`, status CHECK, token-digest CHECK, status/effect indexes.
  - Trigger enforces immutable binding fields, version increment, legal state transitions, terminal states, decision metadata, and consumed-effect binding.
  - Because it has `tenant_id`, the existing RLS sweep automatically enables/FORCEs RLS and installs the frozen T3 GUC policy. Re-runs do not append a duplicate migration report.

## Tests

Command discipline used:
```powershell
$env:ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test'
$env:PYTHONPATH='D:\all\pythoncode\atlas-agent-runtime-evaluation\src'
.\.venv\Scripts\pytest.exe tests/test_t5_approval.py -q
.\.venv\Scripts\pytest.exe tests/test_t4_authorization.py -q
```

Results:
- `tests/test_t5_approval.py`: **17 passed**.
- `tests/test_t4_authorization.py`: **18 passed**.
- Combined T3 runtime isolation + T4 authorization + T5 approval: **50 passed**.
- `py_compile`: all changed Python sources compile.
- `git diff --check`: clean.

Compatibility observations:
- `tests/test_t4_adversarial.py`: 24 passed, 3 expected W1-boundary failures (`E5`, `E6`, `E10`) because runtime paths still terminate at the new fail-closed `L5:approval_required` gate. They require W2 runtime/effect integration, which was explicitly outside this work order. Assertions were not weakened.

## Known limitations / handoff
1. Runtime integration is intentionally untouched: `t1_runtime.py`, `_t2_stub_worker.py`, `effects/service.py`, and T5 contract docs are unchanged.
2. W2 must wire `_authorize_effect_core` / `EffectService.execute_effect` to T5 validation and transactional consumption on the same PostgreSQL transaction.
3. Existing T4 positive controls and concurrent same-key controls cannot execute until W2 supplies a valid server-created approval and calls `ApprovalLedger`.
4. Approval policy is frozen to `execute_refund` / `booking`; other actions fail closed.
5. No real approval UI/identity provider is introduced; both requester and approver must still be trusted `SecurityContext` values.

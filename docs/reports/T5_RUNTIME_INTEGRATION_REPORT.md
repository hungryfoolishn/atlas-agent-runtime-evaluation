# T5 Runtime Integration & Adversarial Testing Report

- Date: 2026-12-13
- Branch: `codex/t5-runtime-adversarial`
- Baseline: `8c7e02f` (`codex/t1-t6-evaluation-harness`)
- Approval core merged: `58e377b` (`codex/t5-approval-core`)
- Scope: W2 runtime/adversarial integration only. W1-owned files were not modified.

## Implementation Summary

### Effect service (`src/atlas_eval/effects/service.py`)
- Added fail-closed `EffectAuthorizationError`.
- Added optional `approval` handle to `execute_effect`.
- `execute_refund` now requires a bound W1 approval grant before any effect path proceeds.
- Fresh claims consume the approval and insert the PENDING effect row inside one PostgreSQL transaction, so consumption cannot be orphaned by a lost claim or crashed claim.
- Replay, terminal replay, UNKNOWN, and live/recovery PENDING paths validate that the approval is CONSUMED and bound to the same effect, operation, tenant, payload hash, args digest, resource, and action.
- The service never consumes an approval on replay or recovery.
- Binding or W1 validation failures are durably audited and raise fail-closed authorization errors.

### Runtime authorization (`src/atlas_eval/t1_runtime.py`)
- The unified `_authorize_effect_core` performs T4 and then preserves the T5 credential handoff when invoked through the refund runtime boundary.
- Credentials (`approval_id` / `approval_token`) may come from tool args or server-issued effect config. They are stripped from strict business args, never hashed as identity, and never persisted.
- If T4 reports `L5 approval_required` and no credential pair is present, the runtime records `approval_validation_failed` and refuses with `EffectAuthorizationError`.
- If a credential pair is present, the runtime proceeds to W1 server-side validation; forged credentials cannot pass by entering this boundary.
- Added `_approval_grant_for_effect`, which builds a W1 execution grant and carries the transactional execution binding.
- Updated LangGraph/DeepAgents and Agno `execute_refund` tools to use the same approval-aware core and `EffectService.execute_effect(..., approval=...)`.
- Kept operation/idempotency binding stable through approval creation, execution, replay, and crash recovery.

### Stub worker (`src/atlas_eval/_t2_stub_worker.py`)
- Refund execution now routes through the same refund-aware runtime core and W1 grant builder.
- Approval credentials come from server-issued effect config; the strict business tool-call payload remains business-only.

### Adversarial tests (`tests/test_t5_adversarial.py`)
New tests use real PostgreSQL and real `ApprovalService` / `EffectService`; neither service is mocked. Coverage includes:
1. direct EffectService refusal without approval
2. LangGraph tool refusal without approval
3. Agno tool refusal without approval
4. forged "approved" model output cannot authorize an effect
5. valid approval positive control plus replay
6. forged business args digest
7. forged approval token
8. cross-tenant approval refusal
9. concurrent consumption/TOCTOU
10. crash recovery using the same consumed approval
11. unauthorized approver refusal
12. self-approval refusal
13. audit failure fail-closed behavior

## Test Results

Environment:
`ATLAS_EVAL_PG_DSN=postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test`

| Suite | Result | Notes |
|---|---:|---|
| `tests/test_t5_adversarial.py` | **13 passed** | Full T5 W2 adversarial/runtime suite passes. |
| `tests/test_effects_protocol.py` + `tests/test_t5_approval.py` | **51 passed** | No T2/W1-core regression observed. |
| `tests/test_t4_adversarial.py` + `tests/test_t4_authorization.py` | **42 passed, 3 failed** | The 3 failures are T4 tests that do not create real W1 approvals; they now receive `EffectAuthorizationError: approval_required`. |
| `tests/test_t3_runtime_isolation.py` + `tests/test_t3_security.py` | **44 passed, 2 failed** | The 2 failures are T3 positive effect tests that call `execute_refund` without W1 approval fixtures. |
| `tests/test_t1_runtime.py` | **4 passed** | Passed after removing the inherited, malformed `GIT_CONFIG_COUNT` environment artifact. |
| `tests/test_t2_deepagents_refund_tool.py` + `tests/test_t2_agno_tool.py` | **12 passed, 18 failed** | The 18 failures are legacy T2 tool tests whose mock contexts cannot create real W1 approvals. |

The requested path `tests/test_t2_effect_protocol.py` does not exist in this branch. The equivalent protocol suite used here is `tests/test_effects_protocol.py`.

### Known expected failures
- T4: `test_e5_stub_worker_requires_authorization`, `test_e6_positive_control_own_tenant_booking_passes`, `test_e10_concurrent_same_key_different_booking_single_effect`
- T3: `test_t3_d_same_key_cross_tenant_effects_are_independent`, `test_t3_f_effect_lookup_and_transition_are_tenant_scoped`
- T2: 18 legacy DeepAgents/Agno refund-tool tests listed above

These failures reflect missing approval fixtures in pre-T5 tests, not weakened enforcement. They are reported without modification.

## Security / Semantics Notes
- Identity is always the server-issued `SecurityContext`; approval credentials are credentials only.
- Approval credentials are never accepted in direct `_authorize_effect_core` business args; the T4 strict schema rejects them there.
- A forged token or mismatched grant is validated by W1 and cannot reach an effect executor.
- Concurrent attempts can yield one fresh execution and a safe replay of the same effect, while exactly one approval consumption, one ledger row, and one journal row remain.
- If audit evidence cannot be written, the operation fails closed.

## Verification
- All changed Python sources and the new test file compile successfully with `python -m py_compile`.
- `git diff --check` is clean.

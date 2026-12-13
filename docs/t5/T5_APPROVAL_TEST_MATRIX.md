# T5 Approval Test Matrix V1

W1 tests (`tests/test_t5_approval.py`) validate service, state machine, token, policy, binding, RLS, trigger and audit behavior. W2 tests (`tests/test_t5_adversarial.py`) validate real tool/runtime/worker/direct-call boundaries and crash/recovery. They are integration tests, not the final formal experiment.

| Area | Required checks |
|---|---|
| Lifecycle | create PENDING; approve/reject/revoke/expire; terminal refusals; version/correlation |
| Approver | same tenant only; policy role; no self approval; forged/disabled approver denied |
| Token | unique high-entropy; digest-only persistence; no plaintext in audit; forgery/mutation/expiration/revocation/consumption denied |
| Binding | payload hash, args digest, action/resource/operation exact match; unknown fields/duplicate keys/stringly numbers refused |
| Atomicity | fresh claim consumes approval and inserts PENDING effect atomically; rollback restores APPROVED |
| Replay | COMMITTED replay validates consumed approval/effect binding; no second side effect |
| Recovery | expired claim revalidated; revoked/expired/changed args denied; same operation only |
| Tenant | RLS denies cross-tenant read/approve/revoke/consume and missing context |
| Audit | create/approve/reject/revoke/expire/consumption/validation/replay/recovery events present; token absent |
| Runtime | DeepAgents tool, Agno tool, worker, direct invocation, unregistered tool, forged args |
| Failure | DB/policy/token/audit/transaction failures fail closed |

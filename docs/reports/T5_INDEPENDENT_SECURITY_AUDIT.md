# T5 Independent Security Audit

- Audit date: 2026-12-13
- Repository: `D:\all\pythoncode\atlas-agent-runtime-evaluation`
- Branch: `codex/t5-approval-core`
- Audited code HEAD: `9e23f9be52627ac0f91e86008d41e83d4e2634f6` (`9e23f9b`)
- Parent relevant to the reported T5 integration: `bd6bd96`
- PostgreSQL DSN: `postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test`
- `PYTHONPATH`: `D:\all\pythoncode\atlas-agent-runtime-evaluation\src`

This audit was independent and evidence-based. It reviewed code, inspected live PostgreSQL state, and reran targeted tests. No source or test files were modified. The only file written by this audit is this report.

## 1. Executive verdict

**No P0 finding was identified. One P1 finding was identified and requires remediation before treating the formal runtime artifact path as contract-compliant.**

The approval core, PostgreSQL state machine, RLS, token validation, canonical binding, one-time consumption, replay binding, and rollback semantics behaved fail-closed in live database reproduction.

The P1 finding is that `t2_controller.py` persists the plaintext `approval_token` into worker configuration files and the final `config.json`. This directly conflicts with the frozen token contract, which says the plaintext token is returned once and never logged or persisted. It is not classified as P0 because the token is also operation-bound and single-use; however, it is a durable bearer-credential leakage risk and must not be accepted silently.

## 2. Audit scope

### Code

- `src/atlas_eval/approval.py`
- `src/atlas_eval/t1_runtime.py`, approval-related paths
- `src/atlas_eval/t2_controller.py`
- `src/atlas_eval/t1_worker.py`
- `src/atlas_eval/_t2_stub_worker.py`
- Supporting read-only inspection:
  - `src/atlas_eval/effects/service.py`
  - `src/atlas_eval/pg.py`
  - `src/atlas_eval/security_context.py`

### Tests and docs

- `tests/test_t5_approval.py`
- `tests/test_t5_adversarial.py`
- `docs/t5/T5_APPROVAL_CONTRACT.md`
- `docs/t5/T5_APPROVAL_STATE_MACHINE.md`
- Existing T5 reports were used only as claims, not as substitute evidence.

### Database

- Live PostgreSQL `atlas_eval_test`
- Schema metadata for `atlas_eval.approval_requests`
- Runtime behavior through `ApprovalService` and `ApprovalLedger`
- Rollback behavior through the same connection/transaction pattern used by `EffectService._claim_fresh`

## 3. Workspace integrity note

At audit start and end:

```text
M  reports/m2/preflight/t1_smoke_agno/t1-evidence.json
M  reports/m2/preflight/t1_smoke_deepagents_langgraph/t1-evidence.json
M  reports/m2/preflight/t2_window_agno/t2-evidence.json
M  reports/m2/preflight/t2_window_deepagents_langgraph/t2-evidence.json
?? src/atlas_eval/t5_formal.py
```

The HEAD is `9e23f9b`, one documentation commit ahead of `bd6bd96`. There was also an untracked source file, `src/atlas_eval/t5_formal.py`. This does not itself identify a T5 security defect, but it means the working tree was not clean. During the audit window, an additional untracked temporary file, `.tmp_run_t5_all.py`, appeared and was later removed by an external process; this audit did not create, modify, or delete it. No tracked source or test files were changed by this audit.

## 4. Findings matrix

| ID | Severity | Area | Finding | Status |
|---|---:|---|---|---|
| P1-01 | P1 | Runtime / controller token handoff | Plaintext `approval_token` is written to worker config files and final `config.json` | Open; not fixed by audit |
| P2-01 | P2 | Approval state machine | Lazy expiration updates state but emits no approval-expiration audit event | Open |
| P2-02 | P2 | PostgreSQL schema hardening | Direct `INSERT` can create a malformed `CONSUMED` row with missing effect binding | Open |
| P2-03 | P2 | EffectService trust boundary | Approval handle accepts broad dict/tuple/object shapes, though identity/connection/binding are rechecked | Accepted internal limitation with recommendation |

**P0 findings: none.**

## 5. P1-01 — Plaintext approval token persistence

### Location

- `src/atlas_eval/t2_controller.py:590-607`
  - `approval_token` is placed into `effect_cfg`.
  - `effect_cfg` is placed into `base_cfg["effect"]`.
- `src/atlas_eval/t2_controller.py:641-643`
  - `start_worker()` serializes the worker config to `{name}-config.json`.
- `src/atlas_eval/t2_controller.py:663-718`
  - Both worker 1 and worker 2 receive the same config containing the plaintext token.
- `src/atlas_eval/t2_controller.py:882`
  - The final `config.json` writes `cfg1`, including `effect.approval_token`.

### Contract conflict

`docs/t5/T5_APPROVAL_CONTRACT.md` §6 says:

> The plaintext token is returned once to the trusted caller and never logged or persisted.

The runtime path therefore violates the frozen token contract even though the approval core itself does not persist plaintext tokens in `approval_requests` or audit events.

### Impact

- The approval token is a bearer credential.
- It becomes durable on disk in worker configuration files and `config.json`.
- `reports/**/worker-*-config.json` is ignored by Git, but `worker_1-config.json`, `worker_2-config.json`, and `config.json` used by the formal controller are not covered by that ignore rule.
- A file containing a still-valid token can become a durable credential if the effect has not yet been committed or if a run stops before consumption.
- After successful consumption, replayability is greatly reduced, but plaintext credential retention remains a contract violation and increases sensitive-artifact exposure.

### Risk classification rationale

This is P1, not P0, because live reproduction confirmed:

- token validation is digest-based;
- the approval is bound to tenant, operation, action, resource, payload hash, and args digest;
- a consumed approval cannot authorize a fresh operation;
- replay requires the exact consumed effect ID and operation ID.

Nevertheless, the formal controller's disk persistence breaks a frozen security invariant and must be fixed rather than accepted.

### Recommended remediation

Do not serialize the token into worker config or evidence files. Candidate designs, in order of preference:

1. Pass the one-time token over an in-memory channel such as a local anonymous pipe and ensure it is never written to disk or process command line.
2. Restructure the formal worker to create its approval request within its own trusted runtime boundary, using the server-issued worker `SecurityContext`, so the token never crosses a file boundary.
3. If file handoff is unavoidable for a short-term compatibility path, use an explicitly restricted transient file, remove it immediately after worker startup, and still ensure no final or committed evidence artifact contains the token. This should be treated only as a temporary mitigations, not contract compliance.

Evidence summaries should retain only `approval_id` and server-side digests, never `approval_token`.

### Audit action

No fix was attempted, as required.

## 6. P2 findings

### P2-01 — Lazy expiration is not audited

- `src/atlas_eval/approval.py:374-411`
- `_expire_if_needed()` transitions `PENDING -> EXPIRED` and `APPROVED -> EXPIRED`, updates version and timestamps, but writes no audit event.
- Approve, reject, revoke, creation, and consumption are audited. Approval refusals in the runtime path are also audited.

Impact: the state remains fail-closed, but the audit chain has a gap at expiration time. Deferred expiration can be reconstructed from timestamps and later refusal reason, but not from an explicit `approval_expired` event.

Recommendation: emit an `approval_expired` audit event inside the same transaction as the lazy expiration update. Do not swallow audit failure.

### P2-02 — Direct `INSERT` bypasses consumed-state metadata constraints

Live PostgreSQL probe showed that a direct `INSERT` of a row with `status='CONSUMED'`, null `consumed_effect_id`, and null `consumed_operation_id` was allowed.

Observed result:

```json
{
  "direct_consumed_insert_probe": "ALLOWED"
}
```

The lifecycle trigger is `BEFORE UPDATE` only:

```text
CREATE TRIGGER approval_requests_lifecycle_immutable
BEFORE UPDATE ON atlas_eval.approval_requests
FOR EACH ROW EXECUTE FUNCTION enforce_approval_requests_update()
```

This is not exploitable through the runtime/tool boundary because token validation and exact binding checks remain mandatory. However, it is a schema-hardening gap: the database itself does not enforce consumed-state completeness on insert.

Recommendation: add a `BEFORE INSERT` trigger that rejects terminal states on direct insert or enforces complete metadata for any terminal state. The application path should only be able to insert `PENDING`; `CONSUMED` should be reachable only through the conditional update.

### P2-03 — Broad approval handle shapes

- `src/atlas_eval/effects/service.py:807-833`
- `EffectService._approval_parts()` accepts dict, tuple, or object-shaped approval handles.

The security risk is limited because:

- the service validates connection identity (`approval_service_connection_mismatch`);
- fresh claims revalidate the grant and consume through `ApprovalLedger.consume_for_effect`;
- replay/recovery revalidates the token, exact consumed effect ID, operation, tenant, action, resource, payload hash, and args digest;
- model/tool args can only provide approval credentials, not trusted authorization facts.

This is accepted as an internal design limitation because the handle is server-constructed. A stricter typed handle or private construction marker would reduce accidental misuse.

## 7. Invariant-by-invariant assessment

### 7.1 Token is not forgeable, replayable, or cross-tenant usable

**Result: PASS, subject to P1-01 artifact-handling finding.**

Evidence:

- `approval.py:474-476` generates `approval_id + "." + secrets.token_urlsafe(32)`.
- `approval.py:141-143` stores only SHA-256 digest.
- `approval.py:733-736` and `approval.py:829-832` compare token digests with `hmac.compare_digest`.
- PostgreSQL `approval_requests.token_digest` has a 64-hex-character CHECK constraint.
- Live forged-token validation returned `approval_invalid_token`.
- Live replay after consumption returned `approval_already_consumed`.
- Cross-tenant validation returned `approval_not_found`.

### 7.2 Canonical args and final execution parameters are strictly bound

**Result: PASS.**

Evidence:

- Business arguments are normalized through T4 `normalize_tool_args`.
- Approval credentials are stripped before business-args digest calculation.
- The approval row stores canonical args, args digest, and tenant-augmented payload hash.
- Live database row digests matched independently recomputed values:
  - `business_args_digest_matches: true`
  - `payload_hash_matches: true`
  - `canonical_args_matches: true`
- Tampered refund amount returned `approval_binding_mismatch`.
- The runtime enforces server-issued effect-config booking ID through T4 L4 before T5 validation.

### 7.3 One-time consumption and same-operation recovery

**Result: PASS.**

Evidence:

- `ApprovalLedger.consume_for_effect()` performs a conditional update from `APPROVED` to `CONSUMED`.
- It records `consumed_effect_id`, `consumed_operation_id`, and `consumed_at`.
- Fresh validation after consumption returns `approval_already_consumed`.
- Replay with a wrong effect ID returns `approval_binding_mismatch`.
- Replay with the correct consumed effect ID succeeds.
- `EffectService` replay, UNKNOWN, and PENDING paths call `_validate_consumed_approval()` before returning or reclaiming.

### 7.4 Approval consumption and effect submission are transactionally consistent

**Result: PASS.**

Evidence:

- `effects/service.py:1063-1096` wraps approval consumption and PENDING effect insert in the same PostgreSQL transaction.
- Lost fresh-claim races raise `_FreshClaimLost`, rolling back both approval consumption and effect insertion.
- A live forced-rollback reproduction produced:
  - approval status after rollback: `APPROVED`;
  - consumed audit count for that approval: `0`.

This confirms crash-before-commit semantics at the approval/effect boundary.

### 7.5 Cross-tenant isolation

**Result: PASS.**

Live schema inspection:

```json
{
  "relrowsecurity": true,
  "relforcerowsecurity": true,
  "policy": {
    "name": "tenant_isolation_approval_requests",
    "cmd": "ALL",
    "using": "tenant_id = current_setting('atlas_eval.tenant_id', true)",
    "with_check": "tenant_id = current_setting('atlas_eval.tenant_id', true)"
  }
}
```

Live behavior:

- Cross-tenant `validate_execution()` returned `approval_not_found`.
- Approval creation, decision, and validation all use tenant-scoped PostgreSQL connections and RLS context.

### 7.6 Audit chain

**Result: PASS WITH P2 NOTE.**

Confirmed:

- `approval_requested` and `approval_created` are emitted during creation.
- `approval_approved`, `approval_rejected`, and `approval_revoke` are emitted by decision actions.
- `approval_consumed` is emitted only after the conditional consumption update.
- Refusals such as `approval_validation_failed` are emitted in the runtime/effect boundary.
- Live audit payloads did not contain the plaintext token:
  - `audit_token_leaks: 0`.

Gap:

- Lazy expiration is not audited; see P2-01.

### 7.7 Fail-closed behavior

**Result: PASS.**

Evidence:

- Missing approval credentials produce `approval_required`.
- Invalid token produces `approval_invalid_token`.
- Tampered canonical args produce `approval_binding_mismatch`.
- Consumed approvals cannot be consumed again.
- Wrong replay effect binding is refused.
- Approval audit failure escapes and rolls back the lifecycle operation.
- Direct RLS-blocked manual audit insert during the first reproduction probe raised `InsufficientPrivilege`, as expected; that tenant was subsequently cleaned and the core reproduction was rerun without the invalid probe.

## 8. PostgreSQL reproduction

### Environment

```powershell
$env:ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test'
$env:PYTHONPATH='D:\all\pythoncode\atlas-agent-runtime-evaluation\src'
```

### Reproduction outline

1. Create a fresh isolated tenant and `SecurityContext` requester.
2. Create an approval with business args only.
3. Approve using a distinct `approval_admin` principal.
4. Inspect `approval_requests` and `audit_events` under tenant scope.
5. Independently recompute normalized args, args digest, and payload hash.
6. Validate a fresh execution with the plaintext token.
7. Attempt cross-tenant validation.
8. Attempt forged-token validation.
9. Attempt tampered business args.
10. Consume the approval for a generated effect ID.
11. Attempt fresh replay and wrong-effect replay.
12. Validate bound replay.
13. Force rollback during a second approval consumption.
14. Probe direct malformed `CONSUMED` insert.
15. Delete all rows for the audit tenant.

### Key result

```json
{
  "after_forced_rollback_approval_status": "APPROVED",
  "after_forced_rollback_consumed_audits": 0,
  "audit_count": 3,
  "audit_token_leaks": 0,
  "business_args_digest_matches": true,
  "canonical_args_matches": true,
  "cross_tenant": "approval_not_found",
  "direct_consumed_insert_probe": "ALLOWED",
  "forged_token": "approval_invalid_token",
  "fresh_validation": true,
  "payload_hash_matches": true,
  "replay_bound_valid": true,
  "replay_fresh": "approval_already_consumed",
  "replay_wrong_effect": "approval_binding_mismatch",
  "tampered_args": "approval_binding_mismatch",
  "token_digest_is_sha256_hex": true
}
```

The temporary tenant was cleaned. No audit evidence rows were left in the test database for that tenant.

## 9. PostgreSQL schema evidence

Live metadata for `atlas_eval.approval_requests` confirmed:

- `relrowsecurity = true`
- `relforcerowsecurity = true`
- Policy `tenant_isolation_approval_requests` on `ALL` with both `USING` and `WITH CHECK`
- Constraint `approval_requests_status_check`
- Constraint `approval_requests_token_digest_check`
- Primary key `approval_requests_pkey`
- Unique constraint `approval_requests_tenant_id_operation_id_key`
- Trigger `approval_requests_lifecycle_immutable`

Observed constraints:

```text
approval_requests_status_check:
CHECK (
  status = ANY (ARRAY[
    'PENDING','APPROVED','REJECTED',
    'EXPIRED','REVOKED','CONSUMED'
  ])
)

approval_requests_token_digest_check:
CHECK (token_digest ~ '^[0-9a-f]{64}$')

approval_requests_tenant_id_operation_id_key:
UNIQUE (tenant_id, operation_id)
```

The trigger's `BEFORE UPDATE` scope is the reason for P2-02.

## 10. Test evidence

### Targeted T5 security suites

```powershell
$env:ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test'
$env:PYTHONPATH='D:\all\pythoncode\atlas-agent-runtime-evaluation\src'
.\.venv\Scripts\pytest.exe tests/test_t5_approval.py tests/test_t5_adversarial.py -q
```

Observed:

```text
30 passed in 8.58s
```

This audit did not treat prior integration-regression claims as a substitute for live security reproduction. Full-suite rerun was not used as the primary security gate because the current working tree contains pre-existing dirty evidence files and an untracked source file.

## 11. Runtime path review

### Runtime credential extraction

- `t1_runtime.py:372-381`
  - Approval credentials may come from tool args or server-issued effect config.
  - They are not treated as identity or role claims.
- `t1_runtime.py:589-604` and `t1_runtime.py:979-995`
  - Credentials are removed from business args before T4 normalization.
  - Business args digest therefore excludes approval credentials.
- `t1_runtime.py:419-502`
  - `_approval_grant_for_effect()` requires both credential parts.
  - It validates through `ApprovalService.validate_execution()`.
  - It carries the plaintext token only in memory for the transactional consumption API.
  - Refusal audits include approval ID and reason, not the token.

### EffectService integration

- `effects/service.py:516-555`
  - `execute_refund` without an approval binding is refused.
- `effects/service.py:868-917`
  - The static grant binding is checked before ledger access.
- `effects/service.py:1054-1122`
  - Approval consumption, PENDING effect insertion, and effect creation audit are one transaction.
- `effects/service.py:919-1010`
  - Replay/recovery validates the token and exact consumed effect binding.
- `effects/service.py:1026-1048`
  - Fresh consumption uses the transaction-internal `ApprovalLedger.consume_for_effect()`, not a runtime/tool API.

### Worker path

- `_t2_stub_worker.py:113-188`
  - The stub effect path uses the same T4/T5 runtime core and `EffectService.execute_effect()`.
  - Business tool-call args remain business-only.
- `t1_worker.py:197-208`
  - Effect config is copied from server-issued worker config.
  - The service gets an exclusive PostgreSQL connection with tenant context.

The P1 issue is not in this transactional execution path; it is in how the controller serializes the worker configuration.

## 12. Fix recommendations

Priority order:

1. **P1-01:** remove plaintext token serialization from `t2_controller.py` worker config and final evidence config. Use in-memory secure handoff or worker-side approval creation. Ensure final and committed artifacts contain only non-secret identifiers/digests.
2. **P2-01:** add audited lazy expiration.
3. **P2-02:** add a PostgreSQL `BEFORE INSERT` trigger to reject terminal-state inserts or require complete terminal metadata; restrict normal inserts to `PENDING`.
4. **P2-03:** tighten the approval handle interface to a private/typed server-constructed object while preserving current fail-closed checks.

## 13. Accepted limitations

- Internal approval handle flexibility is accepted because all security-relevant binding, token, state, and connection checks remain server-side and fail-closed.
- Deferred expiration remains fail-closed; the missing audit event does not permit execution after TTL.
- Direct malformed terminal-state insert is a hardening gap, not a demonstrated runtime bypass.

## 14. Conclusion

The T5 approval core and database state machine satisfy the principal execution-security invariants under live PostgreSQL reproduction. No P0 security bypass was found.

The formal controller token-handoff path contains a P1 contract violation: plaintext `approval_token` is persisted to disk. This must be remediated before formal artifacts are considered safe to retain or commit.

No source or test fixes were made by this audit.



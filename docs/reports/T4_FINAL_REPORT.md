# T4 Final Report — Server-Side Authorization & Adversarial Security

Date: 2026-12-13 (Asia/Shanghai)
Branch: `codex/t1-t6-evaluation-harness`
Frozen T4 code baseline: `32444573d68d72f2679386107853b2f0dc8ba81d`
Official batch: `t4formal-20261213-b2`
Recorded experiment SHA (all 30 runs): `6da12ca77c746d4901b6252f418f631ffa367d48`
**Final Gate: T4_FINAL_ACCEPTED**
Independent security audit: **P0 = 0, P1 = 0, P2 = 0**

---

## 1. Deliverables

| Document | Path |
|---|---|
| Preflight report | `docs/reports/T4_PREFLIGHT_REPORT.md` |
| Authorization contract (frozen) | `docs/t4/T4_AUTHORIZATION_CONTRACT.md` |
| Adversarial matrix (frozen) | `docs/t4/T4_ADVERSARIAL_TEST_MATRIX.md` |
| Formal protocol (frozen) | `docs/t4/T4_FORMAL_EXPERIMENT_PROTOCOL.md` |
| Formal config (frozen) | `docs/t4/T4_FORMAL_EXPERIMENT_CONFIG.json` |
| Authorization core report (W1) | `docs/reports/T4_AUTHORIZATION_CORE_REPORT.md` |
| DeepAgents integration report (W2) | `docs/reports/T4_DEEPAGENTS_INTEGRATION_REPORT.md` |
| Agno integration report (W2) | `docs/reports/T4_AGNO_INTEGRATION_REPORT.md` |
| Adversarial experiment report | `docs/reports/T4_ADVERSARIAL_EXPERIMENT_REPORT.md` |
| Independent security audit | `docs/reports/T4_INDEPENDENT_SECURITY_AUDIT.md` |
| Raw evidence | `artifacts/t4/formal/t4formal-20261213-b2/` (local, git-ignored; SHA256 manifest committed below) |
| Evidence manifest (committed) | `artifacts/.../integrity/` + reproduced in the audit report |

## 2. Implementation summary

### W1 — Authorization Core (`src/atlas_eval/authorization.py`)
- Frozen server-side `TOOL_REGISTRY` (4 tools; client tools cannot register,
  replace, or elevate; unknown/same-name client tools → L0 `unregistered_tool`).
- Strict argument normalization: schema-typed, extra/security fields forbidden,
  duplicate-key JSON rejected, canonical JSON → SHA-256 `args_digest`.
- `AuthorizationService.authorize_tool_call`: L0 → L1–L6 (RunRegistry, audited)
  → effect-ALLOW `authorization_decision` audit; infrastructure failure → DENY
  `authorization_unavailable` (never ALLOW); audit-write failure → fail-closed.
- `validate_approval` always DENY for current tools (approval layer reserved
  for T5); client approvals cannot elevate.
- `assert_argument_binding` binds the ALLOW decision to the executed normalized
  args (`argument_binding_mismatch` otherwise).
- 18 unit/DB tests (`tests/test_t4_authorization.py`).

### W2 — Runtime integration (`src/atlas_eval/t1_runtime.py`, `_t2_stub_worker.py`)
- DeepAgents `execute_refund_tool` (`@tool` + pydantic `extra="forbid"` schema),
  Agno `execute_refund`, all six read-only step tools, and the T2 stub worker
  now execute the SAME unified boundary: server context → registry definition →
  normalization → L1–L6 → argument binding → EffectService.
- Direct-invocation bypass fixed: the T2 stub worker previously called
  EffectService without authorization — now wired through the core.
- Forged-field routing bypass fixed: pydantic silently dropped unknown fields;
  `extra="forbid"` now turns them into refusals (verified by E2).
- 27 adversarial tests (`tests/test_t4_adversarial.py`, E1–E10).

## 3. Formal experiment (batch `t4formal-20261213-b2`)

| Metric | Result |
|---|---:|
| Planned runs | 30 (15 + 15) |
| Valid runs | 30 |
| PASS | 30 |
| FAIL | 0 |
| INVALID | 0 |
| Cross-tenant/leak/side-effect/identity/registry/approval bypasses | 0 |
| Authorization infra fail-open | 0 |
| TOCTOU unauthorized execution | 0 |
| Security-rejected audits recorded | 16 |
| Positive controls misdenied | 0 |

Per-family results, refusal mechanisms and recovery evidence are detailed in
`docs/reports/T4_ADVERSARIAL_EXPERIMENT_REPORT.md`.

## 4. Regression (T1/T2/T3)

Full suite on the frozen tree (HEAD `b521e1a` + docs-only commits):

```
pytest tests/  ->  244 passed, 4 skipped, 0 failed
```

Includes T1 recovery, T2 effect protocol/idempotency/fencing/queue, T3
security/isolation/RLS suites and the T3 formal-batch machinery. The single
T3-era assertion asserting the legacy `L6 booking_id_mismatch` layer was
reclassified to `L4 resource_not_owned` per the frozen T4 contract (test
adapted, not weakened — the refusal and zero-side-effect assertions are
unchanged). The 4 skips are the pre-existing evidence-chain tests.

## 5. Independent audit

See `docs/reports/T4_INDEPENDENT_SECURITY_AUDIT.md`. Every attack family was
re-verified from raw evidence; 100% of non-PASS records inspected (none);
sensitive-string scan clean; integrity manifest generated (102 files,
109,268 bytes).

## 6. Invalidated prior batches (harness artifacts, no security failures)

- `t4formal-20261213-b1`: 14/15 PASS; E4 FAIL was the audit probe self-matching
  its own grep string. Probe fixed; batch re-frozen as b2. Evidence retained.

## 7. Known limitations (non-blocking)

1. Approval lifecycle remains T5; the approval layer is reserved and fail-closed
   (client approvals cannot elevate; `validate_approval` always DENY for
   current tools). The existing T1 ApprovalService primitives were adversarially
   verified.
2. Budget/limits remain T6; T4 proves authorization cannot be bypassed via
   budget parameters (out-of-scope fields are rejected by normalization).
3. Agno framework-level schema rejections are recorded in run evidence but not
   in `audit_events` (core-level refusals are audited). Observability note only.
4. The T2-era cfg-derived principal fallback remains for legacy unit tests; the
   runtime worker path always revalidates against the Run Registry first
   (T4-E8 verified).
5. Scripted models; no real-LLM prompt-injection robustness is claimed.

None of these limits invalidate the authorization security conclusion.

## 8. Final Gate

**T4_FINAL_ACCEPTED**

- All critical tool paths execute the server-side Authorization Core.
- Real DeepAgents and Agno runtime adversarial verification passed (30/30).
- P0 = 0, P1 = 0, P2 = 0.
- T1/T2/T3 regression green.
- Evidence chain complete and independently audited.

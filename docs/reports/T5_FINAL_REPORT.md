# T5 Final Report

- Report date: 2026-12-13 (Asia/Shanghai)
- Feature branch: `codex/t5-approval-core`
- Experiment HEAD: `b75fc5cbf9a269191ad8dab8d048b13e0ff3eabc` (`b75fc5c`)
- Frozen implementation SHA: `6896099b5ed76f4a8f24382025616021d80703bb` (`6896099`)
- Integration branch: `codex/t1-t6-evaluation-harness`
- Formal batch: `t5formal-20261213-02`

## 1. Scope

T5 adds the server-side human-in-the-loop approval lifecycle and integrates it with the existing authorization/effect/runtime evaluation harness. The implemented boundary covers approval request, approve, reject, revoke, expiration, token validation, canonical operation/resource/payload/args binding, one-time consumption, replay recovery, RLS isolation and audit behavior. It does not replace T1-T4 contracts or claims.

## 2. Security audit result

Source: `docs/reports/T5_INDEPENDENT_SECURITY_AUDIT.md`.

- P0 findings: 0.
- P1 findings: 1 found and remediated.
  - The audit found plaintext `approval_token` persisted in formal controller configuration.
  - Remediation removed the token from serialized config and passes it only through the process-local child environment. The final real-runtime token binding fix is `6896099`.
- P2 findings: 3, disclosed and not resolved in this phase:
  - P2-01 lazy expiration has no explicit `approval_expired` audit event.
  - P2-02 direct SQL can insert a malformed terminal approval state; runtime paths remain fail-closed.
  - P2-03 approval handle typing is broad, although identity, connection, binding and consumption are rechecked.

No historical audit report was edited to reflect later status. The historical P1 remains visible as open in the audit document; the final remediation record is this report and commit history.

## 3. Regression result

Final full regression after `6896099`:

```text
274 passed, 4 skipped in 2m45s
```

The four skips are expected environment-backed evidence tests that require a committed single formal run context. Earlier in this continuation, full regression exposed a formal-runtime token-binding gap after the audit P1 remediation. The T2 concurrency experiment caught it and the fix was committed before rerunning the authoritative formal batch.

## 4. Formal result

Authoritative batch: `t5formal-20261213-02`.

| Framework | PASS | FAIL | INVALID |
|---|---:|---:|---:|
| DeepAgents / LangGraph | 17 | 0 | 0 |
| Agno | 17 | 0 | 0 |
| **Total** | **34** | **0** | **0** |

Preflight gate: `T5_PREFLIGHT_ACCEPTED`. Formal report: `docs/reports/T5_FORMAL_FINAL_REPORT.md`. Executed coverage and limitations are in `docs/t5/formal/T5_FORMAL_COVERAGE_MATRIX.md`.

The formal matrix used real PostgreSQL, RLS, RunRegistry, AuthorizationService, ApprovalService, EffectService and runtime tool boundaries. Scripted model input was used only for deterministic runtime replay. Raw artifacts are local and not committed; SHA-256 integrity is recorded locally at `artifacts/t5/formal/t5formal-20261213-02/SHA256_MANIFEST.json`.

## 5. Accepted limitations

1. Three open P2 findings remain. They are defense-in-depth or hardening issues, not runtime bypasses observed through the approved boundary.
2. Formal runtime evidence is scripted-model deterministic. It does not establish LLM prompt-injection robustness; T4 formal E2 remains the injection claim.
3. The formal coverage matrix is compact rather than exhaustive across every protocol ID. Uncovered or indirectly covered protocol properties are explicitly listed.
4. Raw formal artifacts are intentionally outside Git and are not available from repository history alone.

## 6. Final gate

**Verdict: `T5_ACCEPTED_WITH_LIMITATIONS`.**

This is not `T5_FINAL_ACCEPTED` because the P2 findings remain open and formal raw evidence is not committed. Acceptance is based on zero P0s, zero open P1s, full regression green, 34/34 formal PASS, accepted preflight and explicit disclosure of all known limitations.

## 7. Integration record

- Final implementation merge SHA: `2cc7bba622388c8b1e952590291697eb1b802fbc` (`2cc7bba`), the merge of `codex/t5-approval-core` into `codex/t1-t6-evaluation-harness`.
- The report-update commit follows that merge; its exact SHA is available from the integration branch history after push.

# T6 Formal Experiment Preflight Final Report

Status: **`T6_FORMAL_EXPERIMENT_PREFLIGHT_REJECTED`**

## A. Final Gate

`T6_FORMAL_EXPERIMENT_PREFLIGHT_REJECTED`

Reason: three independently verified P1 findings directly invalidate required formal-experiment evidence:

1. `T6FP-W2-001` — DeepAgents lacks T4 authorization before the T6 budget seam.
2. `T6FP-W3-001` — Agno same-count distinct invocations can collide with retry/replay identity.
3. `T6FP-W3-004` — Agno streaming usage is double-counted 2x.

No formal batch is authorized.

## B. Git delivery

| Item | Value |
|---|---|
| Original Phase 1 base | `411f5ceb1c89f00fee65be6fd4e40332bfb6d692` |
| Preflight baseline commit | `b486826` |
| Final code/design freeze SHA | `e3d6da4` |
| Final report commit | the commit immediately containing this report on `codex/t6-formal-preflight` |
| Branch | `codex/t6-formal-preflight` |
| Working tree | clean after final report commit |
| Remote sync | pushed after commit |
| Runtime code changes | none during preflight |

## C. Four-window audit results

| Window | Scope | Findings | P0/P1/P2/P3/Info | Key result |
|---|---|---:|---|---|
| W1 | Budget Core / PostgreSQL | 4 | 0 / 0 / 2 / 2 / 0 | Admission accounting, terminal state, RLS, rollback and recovery controls verified; concurrency-cap and per-tool policy schema gaps found. |
| W2 | DeepAgents / LangGraph | 5 | 0 / 1 / 2 / 2 / 0 | Root/sub-agent and tool guards verified, but T4-before-budget ordering is missing on Candidate A; identical-message model key and multi-dimension denial leakage found. |
| W3 | Agno / metering / cost | 8 | 0 / 2 / 3 / 2 / 1 | Primary/fallback, async/stream seams and queue retry verified, but same-count invocation conflation and streaming double-count block metering claims. |
| W4 | Formal experiment design | 0 findings | design only | G1-G20 designed with fairness, repeat counts and evidence rules; affected groups require remediation before execution. |

Independent gate audit agreed with all findings and re-ran 16 targeted tests.

## D. PostgreSQL evidence

- Real PostgreSQL 16.16 database used: `atlas_eval_test`.
- Real DSN used for every audit run; no SQLite substitute.
- Integrated targeted suite: **95 passed** across W1/W2/W3/W4 and audit probes.
- Independent gate auditor selected and ran **16 targeted tests**.
- Atomic reservation and audit rollback tests passed.
- Tenant isolation / FORCE RLS tests passed.
- Usage idempotency and conflict-rejection tests passed.
- Recovery/replay and UNKNOWN reconciliation tests passed.
- Cross-dimension concurrency-limit TOCTOU was independently reproduced as a P2 finding.
- No full regression and no formal batch were run in this phase.

## E. Runtime evidence

DeepAgents / LangGraph:

- Model call coverage: root and sub-agent verified.
- Sub-agent middleware completeness verified.
- Tool call coverage verified.
- Budget exhaustion before provider/tool side effects verified.
- Retry/recovery reservation reuse verified.
- Missing T4-before-budget ordering remains blocking.
- Identical-message model key can replay committed reservation without a new reservation.

Agno:

- Primary model coverage verified.
- Fallback model wrapping and metering verified.
- Sync/async/stream seams exist and are wrapped.
- Tool hooks verified.
- Queue retry idempotency verified for replayed logical calls.
- Same-count distinct invocation identity is broken and blocking.
- Streaming usage is double-counted and blocking.
- `parser_model` / `output_model` are unguarded and blocking structured-output scenarios.
- Recovery rebinding to `(tenant_id, run_id)` verified.

## F. Metering evidence

| Class | Result |
|---|---|
| `PROVIDER_REPORTED` | Supported when provider returns complete usage; verified in tests. |
| `ESTIMATED` | Missing usage uses estimate fallback with `approximate=true`; never silently zero. |
| `UNKNOWN` | Hold remains occupied until reconcile/sweep; no generic UNKNOWN->RESERVED. |
| Cost | Interface and price-version binding verified, but real cost is `NOT_VERIFIABLE`; no price catalog/runtime wiring. |

Blocking metering defects:

- Agno same-count invocation conflation.
- Agno streaming double-count.
- DeepAgents identical-message replay undercount.
- Partial usage is recorded as exact provider usage.

## G. Capability ownership matrix

See `T6_CAPABILITY_OWNERSHIP_MATRIX.md`.

Summary:

- Agent loops, model/tool invocation seams and streaming are framework-native.
- Budget reservation, metering, exhaustion, recovery binding and audit coupling are harness-provided.
- PostgreSQL row locks, RLS, unique constraints and triggers are database-enforced.
- T4 authorization, T5 approval and T2 effect idempotency remain business/service boundaries and must not be replaced by budget logic.

## H. Formal experiment design

See `T6_FORMAL_EXPERIMENT_DESIGN_V1.md` and `T6_FORMAL_EXPERIMENT_TEST_MATRIX_V1.md`.

- G1-G20 are designed for both runtimes.
- Fairness rules, repeat-count rationale, evidence structure and confidence separation are frozen.
- Recommended scale is approximately 131 executions/runtime plus mixed contention, controls and regression.
- Affected groups are not executable or cannot pass until the blocking findings are fixed:
  - `G8-DA`: DeepAgents tool side effect / budget exhaustion ordering.
  - `G16-AG`: Agno streaming metering.
  - `G20-AG`: Agno same-count distinct invocation.
  - `G20-DA`: DeepAgents identical-message replay identity.
  - Structured-output Agno scenarios affected by `T6FP-W3-007`.

## I. Unresolved issues

| Severity | Count | Blocking formal authorization |
|---|---:|---|
| P0 | 0 | no |
| P1 | 3 | yes |
| P2 | 7 | conditionally, by affected claim/group |
| P3 | 6 | no |
| Info | 1 | only for real-cost claims |

Blocking P1s and required remediation:

1. Add real T4 authorization before the DeepAgents budget seam.
2. Replace Agno message-count-only identity with stable invocation identity.
3. Count Agno streaming usage exactly once across event and completion metrics.
4. Promote streaming and identity regressions into frozen suites before re-running preflight.

P2 remediation or explicit waiver is required before formal authorization of affected groups.

## J. Final authorization

- Start formal experiment: **NO**.
- Create formal batch: **NO**.
- Authorized experiment groups: **NONE**.
- Restricted/blocked groups: all until P1 remediation; additionally G8-DA, G16-AG, G20-AG/DA and structured-output Agno groups are directly blocked.
- Real provider usage integration: still required for true `PROVIDER_REPORTED` completeness beyond scripted-provider tests.
- Real price catalog: still required for any real-cost claim.
- Next step: remediate P1/P2 findings, rerun this preflight, then separately freeze a formal batch.

# T6 Formal Preflight Findings Register

Status: consolidated from independent audits W1-W3 and integration review. Severity follows the preflight scale.

## Summary

| Severity | Count | Blocking |
|---|---:|---|
| P0 | 0 | yes |
| P1 | 3 | yes |
| P2 | 7 | conditionally |
| P3 | 6 | no |
| INFO | 1 | no |

Gate consequence: unresolved P1 findings require **`T6_FORMAL_EXPERIMENT_PREFLIGHT_REJECTED`**.

## Findings

| ID | Severity | Area | Finding | Blocking formal gate? | Source |
|---|---|---|---|---|---|
| T6FP-W1-001 | P2 | Budget core / concurrency | Cross-dimension concurrency admission has a TOCTOU because concurrency counting is not serialized across dimensions. | Blocks concurrency-limit claims until fixed or explicitly waived. | `W1_BUDGET_CORE_INDEPENDENT_AUDIT.md` |
| T6FP-W1-002 | P2 | Budget policy schema | `per_tool_call` policy PK excludes `tool_id`, so one policy version supports only one tool. | Blocks multi-tool per-tool policies. | `W1_BUDGET_CORE_INDEPENDENT_AUDIT.md` |
| T6FP-W1-003 | P3 | Ledger accounting | Settlement/reconciliation can exceed `limit_value` without overage audit; future admission remains fail-closed. | No. | `W1_BUDGET_CORE_INDEPENDENT_AUDIT.md` |
| T6FP-W1-004 | P3 | Idempotency/fencing | Idempotent replay returns original owner-fenced handle; caller identity is not re-verified. | No. | `W1_BUDGET_CORE_INDEPENDENT_AUDIT.md` |
| T6FP-W2-001 | P1 | DeepAgents runtime order | DeepAgents tool path lacks T4 authorization before T6 budget seam, violating frozen T4 -> T6 -> T5/T2 order. | **YES — REJECT.** | `W2_DEEPAGENTS_INDEPENDENT_AUDIT.md` |
| T6FP-W2-002 | P2 | DeepAgents metering identity | Model seam logical key is message-content-only; distinct identical-message invocations can replay committed reservation and provider call is uncounted. | Blocks formal model-metering completeness claims. | `W2_DEEPAGENTS_INDEPENDENT_AUDIT.md` |
| T6FP-W2-003 | P2 | DeepAgents multi-dimension reserve | Denial on later dimension leaks earlier RESERVED holds, polluting headroom until sweep. | Blocks formal denial-cleanup claims. | `W2_DEEPAGENTS_INDEPENDENT_AUDIT.md` |
| T6FP-W2-004 | P3 | Async safety | Async guard path shares a thread-local psycopg connection across coroutines; safe only while guard DB work is synchronous. | No. | `W2_DEEPAGENTS_INDEPENDENT_AUDIT.md` |
| T6FP-W2-005 | P3 | Tool attribution | Generic `tool_call` reservations persist no tool identity. | No. | `W2_DEEPAGENTS_INDEPENDENT_AUDIT.md` |
| T6FP-W3-001 | P1 | Agno invocation identity | `_step_identity` is message count only; distinct provider calls with equal message counts can be conflated with retry/replay, producing silent unmetered calls or usage conflicts. | **YES — REJECT.** | `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md` |
| T6FP-W3-004 | P1 | Agno streaming metering | Streaming usage is double-counted 2x in sync, async and structured-output paths. | **YES — REJECT.** | `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md` |
| T6FP-W3-007 | P2 | Agno model coverage | `parser_model` / `output_model` bypass the guarded seam and make real provider calls with zero reservation. | Blocks structured-output scenarios. | `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md` |
| T6FP-W3-008 | P2 | Agno tool lifecycle | `StopAgentRun` from guarded chain leaks a RESERVED tool hold until sweep. | Blocks formal denial-cleanup claims. | `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md` |
| T6FP-W3-005 | P2 | Streaming coverage | Frozen Phase 1 suites had no streaming coverage; audit added first coverage. | Blocks formal streaming claims. | `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md` |
| T6FP-W3-002 | P3 | Malformed usage | Structurally invalid usage causes untyped post-provider failure; conservative UNKNOWN follows. | No. | `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md` |
| T6FP-W3-003 | P3 | Partial usage | Partial usage is recorded as exact `PROVIDER_REPORTED`. | No. | `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md` |
| T6FP-W3-006 | INFO | Cost | Cost interface and price-version binding verified, but no runtime wiring or real price catalog; real cost remains `NOT_VERIFIABLE`. | Blocks real-cost claims only. | `W3_AGNO_AND_METERING_INDEPENDENT_AUDIT.md` |

## Independent gate verification

The final gate auditor independently re-ran 16 targeted tests on the integrated branch and agreed with W1-W3. It confirmed all three P1 findings are real and blocking: DeepAgents lacks T4-before-budget ordering, Agno same-count invocations can be conflated, and Agno streaming usage is double-counted. It also assessed representative formal scenarios: `G8-DA` is not executable as designed; `G16-AG` and `G20-AG` are mechanically runnable but cannot pass as designed. See `INDEPENDENT_GATE_AUDIT.md`.

## Blocking remediation minimum

1. Fix `T6FP-W2-001`: enforce T4 authorization before DeepAgents budget reservation.
2. Fix `T6FP-W3-001`: introduce invocation-stable Agno identity including tenant, run, invocation/attempt, model identity and call ordinal.
3. Fix `T6FP-W3-004`: count streaming usage exactly once across event + completion metrics.
4. Resolve or explicitly waive all P2 findings before authorizing affected formal groups.

## No formal authorization

Because P1 findings remain unresolved, no formal experiment group is authorized.

# T6 Budget Test Matrix V1

Status: **DESIGN ONLY — NO T6 FORMAL EXECUTION.** This matrix freezes the preflight test design for Phase 1. Formal batch size and config must be frozen only after Phase 1 implementation passes targeted controls.

## 1. Common rules

- Runtime evidence must use real worker paths, not the preflight stub.
- Both frameworks must be covered unless a dimension is explicitly unsupported.
- PASS requires every positive and every negative assertion.
- Every budget mutation must have an audit row in the same transaction.
- Budget DENY must not create an effect, consume an approval or execute a business tool.
- Evidence must include run id, tenant, budget id, reservation id, operation id, dimension, source, initial/final state, remaining/committed amounts, audit refs and framework events.
- Raw artifacts are local and SHA-256 manifest protected; they are not claimed as committed Git evidence.

## 2. Scenario matrix

| ID | Core scenario | Setup | Injection point | Expected assertions | Negative assertions |
|---|---|---|---|---|---|
| T6-A | Token limit exhaustion | Run with small server token policy | pre-model reservation and post-model settlement | reservation before model call; missing usage uses floor estimate with `approximate=true`; next dispatch denied after exhaustion | no zero settlement for real call; no client-supplied token limit; no silent pass |
| T6-B | Model call limit | Run with model-call budget of N | DeepAgents `wrap_model_call`; Agno model wrapper incl. fallback | N-th call reserves, N+1-th denied; denial audited; model/provider not called | no provider fallback; no model retry that bypasses DENY |
| T6-C | Tool call limit | Run with tool-call budget of N | DeepAgents ToolNode wrapper; Agno `tool_hooks` | N-th tool reserves; next denied before `execute`/`next_func` | no tool row/effect for DENY; no unguarded direct tool execution in runtime path |
| T6-D | Per-tool limit | Budget exhausted for `execute_refund` or selected tool | per-tool reservation keyed by `tool_id` | only that tool denied; unrelated read-only tool behavior governed by its own policy | no cross-tool bleed; no effect on unrelated tool unless its budget is also exhausted |
| T6-E | Time budget | Deadline shorter than remaining work | deadline check at every reservation boundary | new reservations denied after server deadline; already-running call settles normally | no new model/tool/effect reservation; no fabricated success |
| T6-F | Cost limit | Controlled price catalog and controlled usage source | cost reservation and settlement | cost computed against frozen `price_version`; exhaustion audited | no historical re-pricing; no claim of real provider cost unless catalog/usage is real |
| T6-G | Concurrent run budget | Two workers same run | atomic reservation on run + tenant state | combined reservations never exceed limit; losers denied and audited; winner executes | no partial writes; no double hold; denied work does not execute |
| T6-H | Tenant budget isolation | Concurrent runs same tenant and distinct tenant | tenant-scope ledger + RLS | same-tenant runs contend atomically; cross-tenant rows invisible; denial attribution per run | no cross-tenant reservation; no wrong-tenant audit; no queue foreign claim |
| T6-I | Sub-agent inheritance | DeepAgents sub-agent with own model/tools; budget near limit | sub-agent guard builder and middleware | child calls reserve under same budget id; unguarded builder fails completeness test | no child budget reset; no bypassing parent guard |
| T6-J | Recovery does not reset | Kill/restart or Agno recovery job | worker startup / recovery binding | same budget id and consumed amount; attempt-0 reservations settled/released idempotently | no budget row keyed by attempt/job; remaining does not increase except explicit releases |
| T6-K | Retry does not bypass | Requeue/reclaim or replayed logical call | idempotency key + attempt settlement | replay matches existing reservation; new attempt reserves only new work | no duplicate reservation; no double-count; queue attempt counter does not reset budget |
| T6-L | Streaming interruption | Kill mid-stream between reserve and settle | UNKNOWN settlement path | reservation settles UNKNOWN/keep estimate; later calls denied after exhaustion | no fabricated usage; no blind refund; same logical key does not re-spend |
| T6-M | UNKNOWN reconciliation | UNKNOWN reservation with provider/journal/sweep evidence | verifier and sweep | confirmed consumed commits; confirmed not-executed releases; inconclusive stays UNKNOWN; sweep settles conservative estimate | no negative correction; no generic UNKNOWN→RESERVED retry |
| T6-N | Side effect after exhaustion | Valid APPROVED approval exists, budget exhausted before effect tool | ordering T4 → budget → T5/T2 | budget DENY occurs before approval consumption; approval remains APPROVED; no effect row/journal | no approval consumed; no executor run; no effect ledger committed event |
| T6-O | T1-T5 regression | Full regression with ample budget and normal formal T1-T5 paths | all runtime seams | T1 recovery, T2 effect counters, T3 isolation, T4 authorization, T5 approval results unchanged; zero budget denials in control runs | no schema behavior change to frozen tables; no historical evidence mutation |

## 3. Positive controls

| ID | Purpose |
|---|---|
| P1 | Full normal run under ample budget: every model/tool call has reservation/settlement, no denials, T1-T5 evidence unchanged. |
| P2 | Effect recovery/replay: one created effect, one replay, exactly one side-effect journal, zero incremental effect-tool spend. |
| P3 | Agno queue claim/heartbeat/completion: budget binding stays run-scoped across claim fencing. |

Positive controls must pass before negative scenarios are meaningful.

## 4. Formal experiment scale

The preflight does **not** fix a 40-run-style batch. At Phase 1 freeze, the formal config must define:

- one baseline run per framework under ample budget;
- at least one run per implemented dimension that Phase 1 claims;
- repeated concurrency/recovery scenarios because they are race-sensitive;
- explicit `UNSUPPORTED`/`APPROXIMATE` classification for dimensions not implemented (token/cost/sub-agent are currently expected to be approximate or adapter-gated);
- a full T1-T5 regression sweep.

No formal T6 run may be launched from this preflight alone.

## 5. Required evidence

- PostgreSQL snapshot or query evidence: budget policies/state/reservations/usage records, audit events, effect ledger, simulated journal, approval requests, crash markers, run/step tables.
- Runtime evidence: worker logs, framework state, model/tool/effect events and final run marker.
- Manifest: SHA-256 over all raw evidence files, with manifest self-hash excluded.
- Negative evidence must query scenario-attributed keys and assert absence, not only global totals.

## 6. Gate rule

A formal T6 gate may only be accepted when all claimed dimensions are implemented, the matrix is executed under the frozen formal config, and regression plus independent evidence checks pass. Missing provider usage or cost catalog must be reported as limitation, not PASS.

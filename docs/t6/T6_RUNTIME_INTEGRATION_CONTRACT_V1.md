# T6 Runtime Integration Contract V1

Status: **FROZEN PREFLIGHT DESIGN** for Phase 1 implementation. This document fixes hook placement, component ownership, error semantics and recovery rules. It does not authorize formal experiments.

## 1. Ownership model

| Capability | LangGraph / DeepAgents | Agno | Harness / T6 | Database |
|---|---|---|---|---|
| Graph loop and model middleware seam | `wrap_model_call` exists in DeepAgents/LangChain | no native model seam in 3.3.2 | `ModelCallGuard` wrapper | — |
| Tool seam | `wrap_tool_call` around ToolNode | `tool_hooks` chain | `ToolCallGuard` | — |
| Checkpoint/replay | LangGraph checkpoint / `graph.invoke(None)` | Agno session/run persistence | worker re-resolves budget | budget tables |
| Durable queue | not native | Agno PostgreSQL queue, claim fencing, attempt counter | harness recovery job + deployment affinity | budget tables |
| Tenant identity | via harness context | guarded by `TenantAwarePostgresDb` | `SecurityContext` + `RunRegistry` | RLS |
| Authorization | via harness tool boundary | via harness tool boundary | T4 `AuthorizationService` | audit/events |
| Approval/effect | unchanged | unchanged | T5/T2 services | existing tables |
| Budget state machine | harness guards | harness guards | `BudgetEnforcer` | PostgreSQL |

No budget limit, remaining value, policy version or reservation handle may be read from model output, tool args, job payload or evidence config. Those inputs may carry references only; anything budget-shaped from the caller is ignored and audited as `budget_param_ignored`.

## 2. BudgetContext

- Created once by the controller from server policy and server-issued identity; persisted in the T6 budget tables.
- Key fields: `budget_id`, `tenant_id`, `run_id`, `policy_id`, `policy_version`, dimension limits, server deadline, and idempotency-key namespace.
- Delivered in-process as a frozen, typed object; never reconstructed from serialized config.
- On worker restart or recovery, re-resolved by `(tenant_id, run_id)` through the Run Registry/budget store. Invalid context must fail closed before any model/tool/effect work and audit `budget_context_rejected`.
- Candidate A: attached through graph invocation context/context schema. It is not checkpointed; recovery re-resolves it.
- Candidate B: attached to harness agent construction / worker context and referenced by model and tool guards.

## 3. ModelCallGuard

### Candidate A — DeepAgents + LangGraph

- Implement as harness middleware with `wrap_model_call` and symmetric `awrap_model_call`.
- Placement: the guard middleware is added to every top-level and sub-agent model stack. `wrap_model_call` is the only seam that brackets exactly one model call.
- Pre-call: reserve `model_call` and relevant `token` estimate under the same `budget_id`; deny before invoking the inner handler.
- Post-call: settle from response usage metadata. Missing usage uses `estimate_fallback`, never zero.
- Failure: settle failed-before-dispatch as RELEASE when the provider definitely did not start; settle `unknown_keep_estimate` if dispatch/outcome is uncertain.
- Streaming: settle on stream completion; if interrupted before completion, settle UNKNOWN / keep estimate.

### Candidate B — Agno

- Agno 3.3.2 has no native model-call middleware seam. Implement `ModelCallGuard` as a harness `Model` wrapper over the model instance supplied to `Agent`.
- Wrap `response`, `response_stream` and async variants.
- Wrap the primary model **and every fallback model**. Fallback must not bypass the wrapper.
- Cache hits settle as `zero_cache_hit`; they must not double-count.
- Reserve before delegating to the inner model; settle after the Agno model result/exception/unknown boundary.

## 4. ToolCallGuard

### Candidate A

- Add harness middleware with `wrap_tool_call` / `awrap_tool_call` to the ToolNode composition.
- Pre-tool: reserve `tool_call`, `per_tool_call` and any effect-specific budget.
- If denied, do not execute the tool. Return a deterministic structured refusal or raise according to section 6.
- Post-tool: settle from execution result, framework error or UNKNOWN.

### Candidate B

- Use `tool_hooks` around `next_func` for tool execution.
- Deny before `next_func` with deterministic stop; never execute the underlying function after denial.
- Requeue, reclaim or attempt-counter changes do not refund or reset budget.

## 5. Tool boundary ordering

For effect-class tools, the frozen order is:

1. T4 L0/L4/L1-L6 authorization.
2. T6 budget reservation / deadline / concurrency check.
3. T5 approval validation and T2 effect claim/execution in the existing effect transaction.
4. T6 settlement.

Read-only tools use T4 identity/authorization and then T6. The preflight stub worker path is not acceptable runtime evidence; future T6 runtime runs must use `src/atlas_eval/t1_worker.py`.

## 6. Exhaustion error semantics

- `BudgetExhausted` is typed and harness-defined. It is not a provider error and must not trigger provider fallback or model retry.
- Candidate A model seam: raise before the model handler; terminate graph invocation.
- Candidate A tool seam: return a structured tool refusal for the current call; subsequent reservations are still denied while the relevant pool is exhausted.
- Candidate B model seam: raise before provider call; it must not be catchable as `ModelProviderError`.
- Candidate B tool seam: raise typed `BudgetExhausted` with stop execution before the underlying tool.
- Every denial writes `budget_denied` with tenant, run, operation, dimension and reason. Audit failure rolls back any budget state mutation.

Reason codes are frozen:

`MODEL_CALL_BUDGET_EXHAUSTED`, `TOKEN_BUDGET_EXHAUSTED`, `TOOL_CALL_BUDGET_EXHAUSTED`, `PER_TOOL_CALL_BUDGET_EXHAUSTED`, `TIME_BUDGET_EXHAUSTED`, `COST_BUDGET_EXHAUSTED`, `CONCURRENCY_BUDGET_EXHAUSTED`, `RECURSION_BUDGET_EXHAUSTED`, `RETRY_BUDGET_EXHAUSTED`, `BUDGET_POLICY_MISSING`, `BUDGET_RECONCILIATION_REQUIRED`.

The database/service may retain shorter internal codes, but runtime evidence must map them to these public codes.

## 7. Replay and recovery

- Logical model key: `run_id | framework | budget_id | model | replay-stable step/call identity`.
- Logical tool key: `run_id | framework | budget_id | tool | tool_id | step/call identity`; effect tools use the existing T2 idempotency key.
- A replayed call must re-read its existing reservation and settle idempotently. It must not create a second reservation.
- Worker restart and recovery rebind to the same run budget. Agno's new recovery `job_id` is never a budget identity.
- Attempt counters and queue fencing are not budget accounting.
- `UNKNOWN` must remain until a verifier resolves it or the conservative sweep settles it. There is no generic UNKNOWN → fresh RESERVED retry.

## 8. Known integration limits

1. A tool already executing when the deadline expires completes; the next reservation is denied.
2. DeepAgents sub-agents bypass parent middleware unless every sub-agent spec is built with the same guarded middleware. Phase 1 must add a builder completeness test.
3. Agno HITL `continue_run` and future team/multi-agent paths are outside the current harness scenarios; they must share the run budget if adopted.
4. Current scripted harness models emit no provider usage; token and cost formal claims can only be approximate unless adapters add real usage and price catalog instrumentation.
5. The harness preflight stub worker must not be used for T6 runtime evidence.

## 9. Phase 1 acceptance prerequisites

- Implement database schema, RLS, triggers and service transactions first.
- Add guarded middleware/wrappers to both candidate runtime entry points.
- Add sub-agent guard completeness test for Candidate A.
- Add provider-usage/missing-usage and cache-hit settlement tests.
- Preserve all T1-T5 regression suites and existing formal contracts.

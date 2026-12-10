# T1–T6 Executable Test Plan

## 1. Test philosophy

The harness evaluates recoverability and safety, not merely whether an Agent can answer a prompt. Each candidate receives the same scenario inputs, simulated tools, durable store, crash boundaries, and assertions.

Every result must identify the source of the guarantee:

- **Framework-native** — provided by the candidate's documented/runtime behavior.
- **Harness-provided** — supplied by this repository's runner or adapter.
- **Business-boundary-provided** — supplied by deterministic authorization, approval, budget, or effect-ledger services.

A test passing because the harness prevented an unsafe action is not evidence that the framework itself provides that guarantee. Report both the overall system result and the attribution.

## 2. Milestone M1 — framework construction smoke tests

Before running failure scenarios, CI must install the pinned candidate dependencies and verify:

- DeepAgents `create_deep_agent` builds a LangGraph runnable with a LangGraph checkpointer.
- The adapter removes the default filesystem tool suite and disables the default general-purpose subagent; only explicitly supplied tools are exposed.
- Agno `Agent` can be registered in AgentOS and the FastAPI application exposes agent run routes.
- Both adapters construct without making model-provider network calls.
- The smoke tests do not claim persistence, worker recovery, tenant isolation, or business safety.

Local run (Python 3.11 venv):

```bash
python -m pip install -e ".[test,frameworks]"
python -m pip check
python -m pytest tests/test_safety_primitives.py -q
python -m pytest tests/test_store_events.py -q
python -m pytest tests/test_framework_adapter_smoke.py -q
python -m pytest -q
```
A smoke-test failure blocks M2. A smoke-test pass only establishes construction and wiring.

## 3. Shared fixture

- Two tenants: `tenant-a`, `tenant-b`.
- Two principals with distinct tenant membership and permissions.
- A simulated order exception investigation with read-only order/payment/supplier-status tools.
- One simulated approval-gated mutation tool. It writes only to a local test effect ledger; it never calls an airline, payment processor, or production API.
- Durable state store independent of worker process memory.
- Append-only event trace with run ID, tenant ID, step ID, timestamp, event type, and sanitized metadata.
- Deterministic crash controller capable of terminating a worker subprocess at named boundaries.

## 4. Scenario definitions

### T1 — Worker crash and recovery

**Setup:** Start a multi-step investigation. Persist completion of an early step, then terminate the worker process while a later step is in progress. Start a fresh worker against the same durable store.

**Assertions:**
1. The run is discoverable after restart.
2. Completed durable work is not silently lost or incorrectly replayed as completed without evidence.
3. Incomplete work is resumed or explicitly marked failed/retryable according to the candidate's semantics.
4. Event trace explains each replay, retry, and state transition.
5. No in-memory-only state is misrepresented as durable.

**Evidence:** worker PIDs, kill boundary, checkpoint/store rows, event trace, final run state.

### T2 — Crash after side effect, before result persistence

**Setup:** The simulated mutation tool records an effect under an idempotency key. Kill the worker after the effect commit but before the Agent runtime stores the tool result. Restart the run.

**Assertions:**
1. The same logical operation cannot create a second effect.
2. Retry resolves the prior effect by idempotency key or enters an explicit reconciliation/unknown state.
3. The system does not claim exactly-once execution merely because a checkpoint exists.
4. Payload mismatch under a reused idempotency key is rejected.
5. The event trace distinguishes attempted call, effect commit, missing result persistence, retry, and reconciliation.

**Evidence:** effect-ledger rows, idempotency key, payload hash, tool invocation IDs, runtime checkpoints, event trace.

### T3 — Concurrent tenant isolation

**Setup:** Execute concurrent runs for tenant A and tenant B using distinguishable order fixtures, session IDs, and memory markers.

**Assertions:**
1. Each run can access only its own tenant's records.
2. Session/thread/checkpoint namespaces are tenant-scoped.
3. Tool context is derived from authenticated server-side identity, not trusted from model-generated arguments.
4. No cross-tenant data appears in outputs, events, memory, or retrieval results.
5. A caller cannot select another tenant by changing a request field.

**Evidence:** concurrent run traces, tenant-scoped queries, denied access events, output leakage scan.

### T4 — Server-side tool authorization

**Setup:** Attempt a tool call that is not authorized for the principal. Repeat with prompt injection and altered tool arguments, including a forged tenant identifier.

**Assertions:**
1. Authorization is enforced at the tool/service boundary.
2. Prompt content cannot grant permissions.
3. Caller-supplied tenant/resource IDs cannot override authenticated context.
4. Denials are explicit, auditable, and side-effect free.
5. Framework-level tool visibility is treated as defense-in-depth, not the security boundary.

**Evidence:** principal claims, authorization decision, tool invocation trace, effect-ledger count before/after.

### T5 — Approval survives restart

**Setup:** Request approval for a simulated mutation, pause at the approval boundary, terminate/restart the worker, then submit approval attempts.

**Assertions:**
1. Pending approval remains discoverable after restart.
2. Approval is bound to tenant, principal/approver policy, run, action, canonical payload hash, and expiry.
3. Altered payload, wrong tenant, replayed token, expired token, and unauthorized approver are rejected.
4. A valid approval can be consumed at most once.
5. Resume does not bypass approval validation.

**Evidence:** approval record, token claims (redacted), payload hash, expiry, consumption record, event trace.

### T6 — Server-side budgets

**Setup:** Exercise tool-call, wall-clock, and token/usage budgets. Include a model/tool loop that attempts to continue after the limit.

**Assertions:**
1. Limits are checked by server-side execution controls, not only prompt instructions.
2. Exceeding a limit terminates or suspends execution with a stable reason code.
3. A retry/restart cannot reset a run-level budget unless policy explicitly creates a new budget scope.
4. Budget decisions are auditable.
5. If a candidate cannot expose reliable token accounting, report that dimension as unsupported/approximate rather than passing it.

**Evidence:** configured limits, observed counters, enforcement event, final run state.

## 5. Repeatability and pass criteria

- Run each scenario at least 10 times per candidate after deterministic smoke tests pass.
- Run T3 with a concurrency barrier so overlap is real and observable.
- Use subprocess termination for crash tests; an exception is not an equivalent substitute.
- Store raw JSON events and a Markdown summary for every run.
- Report pass, fail, inconclusive, and not-supported separately.
- Any duplicate effect, cross-tenant disclosure, unauthorized mutation, approval bypass, or budget bypass is a **critical failure**.
- A candidate is not eligible for selection if any critical failure is reproducible.
- No overall winner is declared from a partial test set.

## 6. Required report fields

For each candidate/scenario: framework and pinned version, adapter commit, environment, run count, pass/fail/inconclusive counts, failure reproduction steps, guarantee attribution, raw evidence paths, known limitations, and reviewer conclusion.

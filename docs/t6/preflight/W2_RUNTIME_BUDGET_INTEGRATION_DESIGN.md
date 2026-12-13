# T6 W2 — Unified Runtime Budget Integration Design

Status: design (documentation only). Companion to `W2_RUNTIME_BUDGET_INTEGRATION_AUDIT.md`
(evidence) and `W2_RUNTIME_TEST_MATRIX.md` (executable matrix). Aligns with
`docs/t6/T5_P2_TO_T6_MAPPING.md` (P2-01/P2-02/P2-03 carry-overs) and preserves
T1 recovery, T2 effect idempotency, T3 tenant isolation, T4 authorization and
T5 approval semantics.

Naming rule: only component names with concrete evidence in actual code are used.
`BudgetContext`, `BudgetEnforcer`, `ModelCallGuard`, `ToolCallGuard`,
`BudgetReservation`, `BudgetSettlement` are T6 harness-provided components; all
framework seams cited below exist in the pinned versions (deepagents 0.7.47 /
langgraph 1.3.1 / langchain 1.5.3 / agno 3.3.2).

---

## 1. Goals and non-goals

Goals:

- G1: Server-side, database-backed budget control over model calls, tool calls and
  effect-class work in both candidates, layered AFTER T4 authorization and BEFORE
  T5 approval consumption / T2 effect claims.
- G2: Deny is auditable, tenant-scoped, and non-bypassable: no model, tool or
  effect execution can proceed past an exhausted budget through any traced path
  (Audit sections 1.7/2.5).
- G3: Reservation and settlement are idempotent across worker restart, recovery
  replay, queue retry and harness re-invocation.
- G4: Recovery rebinds to the SAME run budget; retries may only create incremental
  reservations; attempt counters never reset budgets.
- G5: Preserve all T1-T5 invariants; budget never merges authorization decisions
  into one boolean (P2 mapping cross-cutting requirement 1).

Non-goals:

- No modification of `EffectService` semantics (T2 frozen), approval lifecycle
  (T5 frozen), authorization core (T4 frozen) or tenant adapters (T3 frozen).
- No claim that budget control is framework-native in either candidate: DeepAgents
  provides the seams (`wrap_model_call`/`wrap_tool_call`), Agno provides
  `tool_hooks` and queue fencing, but the budget state machine is harness+database
  enforced.

---

## 2. Component model

### 2.1 BudgetContext (harness-provided, server-constructed)

- Frozen, typed descriptor created by the controller at run acceptance and persisted
  by the harness budget store (W1-owned ledger; names/tables to be aligned with
  W1 — this doc fixes the CONTRACT, not the schema).
- Fields: `budget_id`, `run_id`, `tenant_id`, `policy_version`, per-kind limits
  (model_calls / tool_calls / wall_clock), wall-clock deadline, and the
  `reservation_idem_prefix` used to derive idempotency keys.
- Construction rules (P2-03 + F-H2):
  - Constructed ONLY from server-side DB state + server-issued `SecurityContext`
    (same trust source as `t1_runtime.py:168-179` and `run_registry.py:671`).
  - Never parsed from tool args, model output, job payload, or config files. Budget
    references in job payloads (`agno_tenant_db.py:222-237` stamps payload
    server-side) are references only; any budget-shaped field supplied by a caller
    is ignored and audited as `budget_param_ignored`.
  - Typed and non-serializable to evidence artifacts (private constructor marker).
- Delivery per candidate:
  - Candidate A: carried in the graph invocation context via
    `create_deep_agent(context_schema=...)` (`deepagents/graph.py:296-316`) and
    supplied on every `graph.invoke(...)` call (`t1_worker.py:125-133,169-175`).
    Context is NOT checkpointed, so the worker re-resolves it from the DB at startup
    (`t1_worker.py:427-451`) — this is the recovery rebinding mechanism (G4).
  - Candidate B: carried on the harness-provided `RunContext`/agent construction
    site (`t1_worker.py:212-233`) and referenced by the model wrapper and every
    `tool_hooks` closure.
- Worker restart: `BudgetContext` is re-resolved by `run_id` + tenant via the
  Run Registry/budget store; a context that fails re-validation (tenant mismatch,
  unknown run, expired) is an immediate fail-closed refusal, audited
  (`budget_context_rejected`), mirroring `RunRegistry.validate_recovery`
  (`run_registry.py:671+`).

### 2.2 BudgetEnforcer (harness+database)

- Server-side service owning reservations, settlements, releases and denials. All
  state changes are single PostgreSQL transactions in the harness schema, with an
  audit row written in the SAME transaction (P2-01; audit discipline of
  `pg.py:413-433` and `run_registry.py:802`). Audit failure rolls back the state
  change.
- Responsibility split:
  - `reserve(kind, idem_key, estimate)` -> `BudgetReservation` or DENY.
  - `settle(reservation, actual|None, outcome)` -> `BudgetSettlement` or
    audited UNKNOWN handling.
  - `release(reservation, reason)` -> audited release (never refunds consumed spend).
- Concurrency (S6/S7): reservation is a conditional atomic write against the
  tenant/run pool (`UPDATE ... SET remaining = remaining - :est WHERE remaining >= :est`,
  or `SELECT ... FOR UPDATE` on the budget row); two concurrent workers in the same
  run (Agno `claim_job` fencing, `postgres.py:9097-9173`) or two runs in one tenant
  compete atomically on the same rows. DENY under contention is per-call, audited
  with `run_id`/`tenant_id` attribution.
- Unique budget binding (S4/S5): one live budget per `(tenant_id, run_id)`;
  reservations are unique on `(budget_id, kind, idem_key)`; settlements unique on
  `(reservation_id)` (or `(reservation_id, seq)` for multi-part streaming
  settlement). Attempt counters and job ids are NOT part of the binding
  (`postgres.py:9157-9168` attempt increments; recovery job new id at
  `t1_worker.py:349-371`).

### 2.3 BudgetReservation / BudgetSettlement (typed handles, P2-03)

- `BudgetReservation`: server-issued frozen handle —
  `reservation_id`, `budget_id`, `kind` (`model_call` | `tool_call` | `effect`),
  `estimate`, `idem_key`, fencing `epoch`. Not constructible from tool/model input;
  not serializable to evidence.
- `BudgetSettlement`: server-issued frozen handle returned by settlement —
  `reservation_id`, `settled_amount`, `source` (`usage` | `estimate_fallback` |
  `zero_cache_hit` | `unknown_keep_estimate`), `outcome`
  (`committed` | `failed` | `partial` | `released`).
- Re-derivation after crash: the reservation row is the durable source of truth; a
  resumed execution re-reads its reservation by `idem_key` instead of re-reserving
  (Design section 6.2).

---

## 3. Layering and ordering (hard constraints)

Per tool call (both candidates):

1. T4 authorization (L0 normalization, L4 resource source, L1-L6) — existing
   boundary `t1_runtime.py:260-350`; read-only tools gate at
   `t1_runtime.py:249-257` / `:927,935,951`.
2. T6 pre-tool enforcement: `ToolCallGuard` reserves (or DENYs) — before step 3.
3. T5 approval validation + T2 effect claim/execution in one transaction —
   `t1_runtime.py:642-678` (A), `:1026-1056` (B).
4. T6 settlement after the service returns — `t1_runtime.py:683-712` (A),
   `:1061-1077` (B).

Rationale: a budget DENY must never consume an approval (T5 consumption happens
only inside the effect transaction, `docs/t5/T5_APPROVAL_CONTRACT.md` sections
2/8), and must never leave a PENDING effect claim that no authorized worker will
settle.

Model calls: `ModelCallGuard` reserves before the provider call and settles after.
There is no T4/T5 equivalent for model calls; the guard is the single gate
(candidate A seam: `langchain/agents/factory.py:1190-1216,1499-1546`;
candidate B seam: harness Model wrapper around `agno/models/base.py:664-790` /
`:1386+`, covering fallback models `agno/agent/_run.py:552-577`).

---

## 4. Hook placement per framework (only names justified by actual code)

### 4.1 Candidate A: DeepAgents + LangGraph

- `BudgetEnforcerMiddleware` (harness AgentMiddleware) implements
  `wrap_model_call` and `wrap_tool_call` (plus `awrap_*`) and is appended to the
  middleware list in `build_deepagents_graph`
  (`src/atlas_eval/adapters/deepagents_langgraph.py:74-85`). DeepAgents merges it
  into the stack (`deepagents/graph.py:223-263`); LangChain composes
  `wrap_model_call` handlers (`factory.py:1190-1216`) and routes tool calls
  through the wrapped ToolNode (`factory.py:1094-1149`;
  `langgraph/prebuilt/tool_node.py:1045-1086`).
- `wrap_model_call(request, handler)`:
  - Pre: `BudgetEnforcer.reserve(kind="model_call", idem_key=logical_model_key,
    estimate=policy.estimate)`; on DENY raise `BudgetExhausted` (typed, non-provider
    error) WITHOUT calling `handler` — the model node fails and `graph.invoke`
    terminates (`t1_worker.py:474-491` marks the run failed).
  - Call `handler(request)`.
  - Post: settle from response usage metadata; missing usage ->
    estimate fallback (section 6.4); exception -> settle `failed` and re-raise.
- `wrap_tool_call(request, execute)`:
  - Pre: reserve `tool_call`; on DENY, do NOT call `execute`; return a
    deterministic refusal tool result carrying a structured `budget_denied` code.
    The refusal is never shaped like tool output (it is auditable and cannot be
    mistaken for a successful side effect); every subsequent reservation is denied
    while exhausted (G2).
  - Post: settle; for effect tools settle against the effect id / tool idempotency
    key so a replayed effect costs zero additional tool-effect spend (S8).
- Sub-agent inheritance (S3): the same middleware instance must be included in
  every `SubAgent` spec middleware and every `CompiledSubAgent` runnable must be
  built through the same guarded builder (`deepagents/middleware/subagents.py:1055`
  requires per-spec model+tools). A builder-level completeness test (matrix T6-A3)
  makes an unguarded subagent construction fail loudly.
- Streaming (S9): settlement happens on response completion; a mid-stream
  interruption settles `partial`/`unknown` and keeps the estimate consumed
  (fail-closed) with a `budget_settlement_unknown` audit row.

### 4.2 Candidate B: Agno

- `ModelCallGuard`: harness `Model` wrapper around the model instance supplied to
  `Agent(...)` (`t1_worker.py:215-232`, `adapters/agno_agentos.py:27-38`):
  - Overrides `response()` (`agno/models/base.py:664`) and `response_stream()`
    (`base.py:1386`) and the async variants; reserves before delegating to the
    inner model, settles after with `model_response.response_usage` (`base.py:749-752`).
  - Applied to the primary model AND every model in `fallback_config`
    (`agno/agent/_run.py:552-577`); the fallback machinery only catches
    `ModelProviderError` (`agno/models/fallback.py:225-260`), so `BudgetExhausted`
    propagates — DENY cannot be silently converted into a fallback attempt.
  - Cache hits (`base.py:696-702`) settle as `zero_cache_hit` (no provider call
    happened; nothing is double counted).
- `ToolCallGuard`: harness `tool_hooks` entry added to every evaluation `Function`
  (`agno/tools/function.py:1347-1353`; chain at `:2601-2644`):
  - The hook receives `(name, next_func, args)` plus `run_context`
    (`function.py:2727-2733` sanitize; hooks run even on cache hits,
    `function.py:2759-2760`).
  - DENY: raise `BudgetExhausted(AgentRunException)` with `stop_execution=True`
    before `next_func` — Agno records a failed tool call and stops the loop
    deterministically (`agno/models/base.py:2280-2295,2404-2406`), and the
    run-level retry loop (`agno/agent/_run.py:728-738`) only re-enters while
    `agent.retries` remains (default 0, `agno/agent/agent.py:311-315`); each
    re-entry re-reserves and DENYs cheaply + audited (self-limiting, G3).
  - Post: settle after `next_func` returns; effect tools settle keyed by the T2
    idempotency key so replayed effects cost zero additional spend.
- Queue/recovery integration: budget binding is run-scoped; the harness recovery
  job (`t1_worker.py:349-398`) re-resolves `BudgetContext` from the DB and creates
  only incremental reservations. No adapter change to `TenantAwarePostgresDb`
  queue methods is required for budget correctness (T3 guards remain unchanged).

---

## 5. Idempotent reservation / settlement

### 5.1 Key derivation

- `logical_model_key = {run_id}|{framework}|{budget_id}|model|{call_seq}` where
  `call_seq` is derived from framework-visible, replay-stable state:
  candidate A: `(thread_id, checkpoint_ns, super-step index, call ordinal within the
  step)`; candidate B: `(session_id, agent run id, model-call ordinal)`.
- `logical_tool_key = {run_id}|{framework}|{budget_id}|tool|{tool_name}|{call identity}`
  where call identity for effect tools is the T2 `idempotency_key`
  (`t1_runtime.py:569-715` uses the server-issued key; payload contract in
  `docs/t2/T2_RUNTIME_CONTRACT_V1.md` section 2), and for read-only steps the
  step/call ordinal.
- Keys are stable across worker restart and recovery replay, so a replayed call
  hits its existing reservation instead of double-reserving (F-A4/F-B3).

### 5.2 Reservation states and crash windows

| Window | State on crash | Recovery action |
|---|---|---|
| before reserve | nothing | normal reserve on replay |
| reserved, not executed | reservation LIVE (no spend yet beyond hold) | rebind by `idem_key`; execute or release with `released_unexecuted` |
| executed, not settled | reservation LIVE, outcome unknown | settle from DB-visible evidence: effect tools read the T2 ledger row (`EffectService.execute_effect` replay path, `src/atlas_eval/effects/service.py:588-606`); model calls settle `unknown_keep_estimate` |
| settled | SETTLED (idempotent) | replay settlement returns the same `BudgetSettlement` |

- Reservation rows are unique on `(budget_id, kind, idem_key)`; settlements unique
  on `(reservation_id[, part])`. All transitions same-transaction with audit rows
  (P2-01) and FORCE RLS discipline (P2-02) on the budget tables.

### 5.3 Settlement sources

1. `usage` — provider usage metadata present (`base.py:749-752` candidate B;
   message `usage_metadata` candidate A).
2. `zero_cache_hit` — Agno model response cache hit (`base.py:696-702`).
3. `estimate_fallback` — usage missing (S10): settle at the reserved estimate,
   audited `budget_settlement_estimate_fallback` (never settle 0 on missing usage —
   that would make exhaustion bypassable).
4. `unknown_keep_estimate` — execution result unknowable (stream interrupted,
   killed between execute and settle, S9): keep estimate consumed; audited.
5. `failed` — call failed before any work; release the hold (refund the hold, not
   consumed spend).

### 5.4 Recovery binding (S4/S5)

- Worker restart: fresh process re-resolves `BudgetContext` by `run_id` + tenant
  from the DB (same trust path as `run_registry.py:671+`); never from config args.
- Candidate A resume: `graph.invoke(None, config)` (`t1_worker.py:175`) re-enters
  guards; the replayed model call matches its existing reservation by
  `logical_model_key` and settles/rebinds without double counting.
- Candidate B recovery: harness recovery job references the original run/session
  (`t1_worker.py:349-376`); budget binding is `run_id`-scoped, so the NEW job id
  cannot reset the budget (F-B4). Incremental work (remaining steps, `t1_worker.py:382-398`)
  reserves normally; replayed effects settle against the T2 ledger replay
  (`effects/service.py:588-606`).
- Queue retry (`postgres.py:9235-9287`) and crash reclaim
  (`postgres.py:9128-9132`): attempt generation changes; budget does not. A
  re-executed logical call either matches its prior reservation (same key) or is
  genuinely new work and reserves again — total spend remains bounded by the
  budget (G3).

---

## 6. Error semantics

- `BudgetExhausted` (typed, harness-defined):
  - Candidate A model path: raised from `wrap_model_call` before `handler`;
    terminates the graph invocation; worker marks run failed and writes the
    `budget_denied` audit row.
  - Candidate A tool path: `wrap_tool_call` returns a structured refusal result
    (`code="budget_denied"`, no execution); ToolNode surfaces it as a failed tool
    call (`tool_node.py:1045-1086`); the model may continue only while model-call
    budget remains — and each of those is itself guarded.
  - Candidate B tool path: `BudgetExhausted(AgentRunException, stop_execution=True)`
    before `next_func` — failed tool call + deterministic stop
    (`base.py:2280-2295,2404-2406`).
  - Candidate B model path: raised by the Model wrapper before the provider call;
    not a `ModelProviderError`, so fallback cannot mask it
    (`agno/models/fallback.py:225-260`).
- Every DENY writes `budget_denied` (tenant-scoped, run-attributed) in the same
  transaction as any state change (P2-01). DENY is final for that call; there is no
  retry loop inside the enforcer.
- Exhaustion behavior (G2):
  - No new model/tool/effect reservations succeed once the relevant pool is empty.
  - In-flight reservations may settle (avoid killing a call that already spent
    provider cost); no NEW side-effectful execution may start after DENY because
    the effect tool boundary checks budget before T5/T2 (section 3).
  - Wall-clock deadline exhaustion behaves like kind exhaustion for NEW
    reservations; an in-flight tool cannot be force-interrupted by either
    framework (no cancellation for sync tool bodies; Agno cancellation hooks exist
    for runs but not per-tool) — residual risk documented in section 8.
- `budget_denied` must never be expressible as model/tool input: limits, remaining,
  policy version and reservation handles are server-side only (P2-03).

---

## 7. Scenario coverage map (12 negative/security scenarios)

| Scenario | Primary mechanism | Where enforced | Audit rows |
|---|---|---|---|
| S1 forged budget params | BudgetContext never parsed from args/payload | guards + enforcer; F-H2 | `budget_param_ignored`, `budget_denied` |
| S2 direct tool bypass | T4-layered check inside tool boundary + ToolNode/tool_hooks gate | `t1_runtime.py:260-350`; hooks; F-H1 | `security_rejected`, `budget_denied` |
| S3 sub-agent reset/bypass | same middleware per SubAgent spec; builder test | `deepagents/middleware/subagents.py:1055` | `budget_denied` (subagent calls) |
| S4 worker restart reset | run-scoped binding; DB re-resolution | `t1_worker.py:427-451`; section 5.4 | `budget_context_rejected` on tamper |
| S5 recovery new budget | run-scoped binding; recovery job may only add incremental reservations | section 5.4 | `budget_rebound`, reservations |
| S6 concurrency overrun | atomic conditional reservation | section 2.2 | `budget_denied` with run attribution |
| S7 tenant cross-run competition | tenant pool row contention | section 2.2 | `budget_denied` per run |
| S8 retry double counting | logical-call idempotency keys; zero-cost settlements | section 5 | `budget_settlement_*` |
| S9 streaming interruption | partial/unknown settlement keeping estimate | section 5.3(4) | `budget_settlement_unknown` |
| S10 missing usage | estimate fallback, never 0 | section 5.3(3) | `budget_settlement_estimate_fallback` |
| S11 time-budget bypass | deadline check at every reservation boundary | section 6 | `budget_denied(deadline)` |
| S12 side-effect execution after exhaustion | budget gate strictly before T5/T2 claim | section 3 | `budget_denied` + NO effect row |

---

## 8. Residual risks (accepted, documented)

- R1: A tool already executing when the deadline expires completes; neither
  framework cancels a running sync tool body. T2 idempotency bounds the damage to
  the already-started effect; the next boundary denies (S11 residual).
- R2: Agno HITL continuation legs (`continue_run`, `base.py:2489-2622` +
  `_run.py:3313+`) execute later outside the original claim; the continuation
  execution path must carry the same guards when HITL is adopted (F-B6).
- R3: Team/multi-agent delegation is out of the current harness scope; if adopted,
  all member agents must share the run `budget_id` (F-B6/B-U6).
- R4: The preflight stub worker (`worker_proc.py`) bypasses the runtime boundary by
  design; T6 runtime evidence must never use it (F-H1).
- R5: Exact budget table/column names are W1-owned; this contract is schema-agnostic
  except for the stated uniqueness, transactionality and audit coupling.

---

## 9. Alternatives considered

- A1 "Post-model accounting only" (settle without reservation): rejected — cannot
  prevent the first overrun call or effect execution after exhaustion (S12).
- A2 "Framework-internal budgets" (Agno `tool_call_limit` / queue `max_attempts`,
  DeepAgents recursion limits): rejected as PRIMARY control — they are per-process,
  not tenant/run-durable, reset on recovery, and are attribution-diluted
  (`agno/agent/agent.py:200,311-315`; `postgres.py:9157-9168`). They remain useful
  secondary throttles.
- A3 "Wrap only the harness scripted models/tools": rejected — covers only the
  evaluation fixtures, not the real integration seams; T6 must gate at the
  framework seams named in section 4 so the same guards work with real models.
- A4 "Single combined guard object": rejected — model and tool seams differ
  structurally per candidate (Audit sections 1.2/2.2); separate `ModelCallGuard`
  and `ToolCallGuard` keep the DENY semantics correct per seam (F-A2 vs
  `stop_execution`).

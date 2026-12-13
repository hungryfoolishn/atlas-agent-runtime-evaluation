# T6 Phase 1 W2 — DeepAgents/LangGraph Budget Integration

Status: **IMPLEMENTED (W2)** — targeted runtime tests only; no formal
experiment was run and no T1-T5 semantics were modified.

- Branch: `codex/t6-phase1-w2-deepagents`
- Base: merge of frozen `codex/t6-phase1-w1-budget-core` into the W2 branch
  (`git merge --no-ff codex/t6-phase1-w1-budget-core`; clean merge, W1 protocol
  semantics untouched).

## 1. Files changed

| File | Change |
|---|---|
| `src/atlas_eval/budget_integration.py` | NEW — real `wrap_model_call`/`wrap_tool_call` budget guard middleware (sync + symmetric async variants), `BudgetRuntime` worker runtime, `BudgetInvocationContext`. |
| `src/atlas_eval/adapters/deepagents_langgraph.py` | Builder wiring: `subagents=`/`budget_middleware=` parameters; guard middleware appended to the top-level stack and injected into every declarative sub-agent spec; the unguarded built-in general-purpose subagent is fail-closed refused when guards are installed and its provider cannot be resolved. |
| `tests/test_t6_deepagents_budget.py` | NEW — real-graph/real-PostgreSQL runtime suite (13 tests). |
| `docs/t6/implementation/W2_DEEPAGENTS_IMPLEMENTATION.md` | NEW — this document. |

`src/atlas_eval/budget.py` was NOT modified: no narrowly justified W1
integration bug was found. One frozen W1 semantic shapes the guard design
(documented in W1 limitations §4): resolved (recovery) contexts carry
`estimate_value=0` projections, so the guard supplies explicit positive
harness-side estimates per dimension instead of relying on policy defaults.

## 2. Guard design

### 2.1 Identity and context (never from model/tool args)

- `BudgetInvocationContext(tenant_id, run_id)` is a frozen dataclass created by
  the harness worker/controller side and passed through LangGraph invocation
  context (`graph.invoke(..., context=...)`). It carries the identity
  REFERENCE only — never limits, never handles — and is not checkpointed.
- `BudgetGuardMiddleware._scope()` reads the identity from
  `request.runtime.context` in every model/tool hook and refuses
  deterministically (`budget_invocation_context_missing`, invalid tenant/run)
  when it is absent or malformed.
- `BudgetRuntime.resolve_context(tenant_id, run_id)` re-resolves the
  server-constructed `BudgetContext` from PostgreSQL on EVERY guarded call via
  `BudgetService.resolve_budget_context` — recovery/worker restart reuse the
  same `(tenant_id, run_id)` binding; unknown runs fail closed
  (`budget_context_rejected`, audited). There is no serialized-context
  reconstruction path anywhere.
- `BudgetRuntime.require_principal()` fail-closes on a missing/invalid
  server-configured worker principal (`budget_invocation_missing_principal`).
- `BudgetRuntime.invoke()/ainvoke()` pre-resolve the context BEFORE the graph
  runs, so identity failures surface before any model/tool work.

### 2.2 Model seam (`wrap_model_call` + `awrap_model_call`)

Per model node evaluation, with deterministic message-digest logical keys:

1. Resolve scope + budget context; require principal.
2. Logical key = SHA-256 over the checkpointed message identities (roles,
   content, tool-call ids) — replay-stable across checkpoint resume and
   worker restart. Operation id = `run_id`.
3. Reserve `model_call` (estimate 1) and `token` (harness estimate, default
   512) under the same owner fence (`w2g-<digest>`), only for dimensions
   published in the server policy catalog. Reservations use
   `make_reservation_key` through the W1 service, so replays re-read the
   existing row instead of double-counting.
4. Any reservation denial raises `BudgetExhausted`/`BudgetError` BEFORE the
   inner handler — a typed harness refusal, never a provider error, never
   retried as a bypass.
5. On success: `model_call` settles `executor_report` actual 1; `token`
   settles `provider_report` with the provider `usage_metadata` total when
   present, otherwise `estimate_fallback` at the reservation estimate
   (`approximate=true`; missing usage is never settled as zero).
6. On any exception/interruption from the handler: both reservations are
   fenced into `UNKNOWN` (`unknown_keep_estimate`) and the original exception
   is re-raised. UNKNOWN keeps occupying the pool until verifier
   reconciliation or the conservative sweep; replay of an UNKNOWN reservation
   raises `BUDGET_RECONCILIATION_REQUIRED` (no generic UNKNOWN → RESERVED).

### 2.3 Tool seam (`wrap_tool_call` + `awrap_tool_call`)

Per tool call, with tool-call-id-based logical keys (stable across replay):

1. Resolve scope + context; require principal.
2. Reserve `tool_call` and `per_tool_call` (tool-scoped) when the policy
   catalog defines them, using the same stable logical key.
3. Denial returns a deterministic structured `ToolMessage` refusal
   (`status="error"`, canonical JSON `{"type": "budget_refusal", "code": ...}`)
   and the underlying tool is NEVER executed. Subsequent reservations stay
   denied while the pool is exhausted.
4. Success settles both dimensions `executor_report` actual 1; tool exceptions
   mark both reservations `UNKNOWN` and re-raise (execution outcome
   uncertain).

The guard never consumes approvals and never claims effects: denial happens
before dispatch, so T5/T2 work cannot start after a budget refusal. Effect
tools keep their frozen internal T4→T5→T2 ordering; the guard wraps the tool
boundary and settles after the outcome.

### 2.4 Sub-agent completeness

`build_deepagents_graph(..., budget_middleware=[...], subagents=[...])`:

- Appends the guard to the top-level middleware stack.
- Injects the guard into every declarative sub-agent spec
  (`inject_budget_middleware_into_subagents`, guard first/outermost).
- DeepAgents additionally inherits the parent's custom middleware into each
  declarative sub-agent stack (name-merged), so the compiled sub-agent stacks
  provably contain the same guard instance (asserted in the builder
  completeness test via the real `create_sub_agent` compilation path).
- The built-in general-purpose subagent (which would bypass guards) must be
  disabled; when the model provider cannot be resolved and the guard is
  installed, the builder raises instead of building an unguarded stack.
- Documented limitation: `CompiledSubAgent` specs (custom runnables) are the
  caller's responsibility and are passed through unchanged.

## 3. Test evidence (targeted, real PostgreSQL 16.16)

Command (PowerShell, from the worktree root):

```
$env:ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test';
$env:PYTHONPATH='<worktree>\src';
D:\all\pythoncode\atlas-agent-runtime-evaluation\.venv\Scripts\pytest.exe -q tests/test_t6_deepagents_budget.py
```

Result: `13 passed` (repeat runs stay green; each test uses a fresh
tenant/run/policy-version triple). Combined targeted W1+W2 run:
`37 passed` (`tests/test_t6_deepagents_budget.py` +
`tests/test_t6_budget_core.py`).

Every test drives a REAL compiled DeepAgents graph
(`build_deepagents_graph`) with the real guard middleware; the scripted
LangChain chat model simulates only the provider boundary (usage metadata
present/absent, provider interruption). Budget state, audits and checkpoint
resumption are PostgreSQL-backed.

Coverage map (frozen matrix → tests):

| Control | Test |
|---|---|
| Positive model + tool calls, reserve/settle with provider usage | `test_positive_model_and_tool_calls_reserve_and_settle_provider_usage` |
| Missing usage → `estimate_fallback`, never zero | `test_missing_usage_settles_estimate_fallback_never_zero` |
| Model-call exhaustion: typed refusal before provider call, audited, subsequent denials | `test_model_budget_exhaustion_raises_typed_refusal_before_provider_call` |
| Tool exhaustion: structured refusal, tool never executes, subsequent denials | `test_tool_budget_exhaustion_returns_structured_refusal_never_executes` |
| Interrupted outcome → UNKNOWN holds, pool occupied, next reservation denied before provider call | `test_unknown_outcome_keeps_hold_and_denies_subsequent_reservations` |
| Recovery/worker restart (TenantScopedSaver + RunRegistry binding), UNKNOWN replay refusal, verifier reconciliation, replay without double-count | `test_recovery_replay_reuses_reservations_without_double_count` |
| Unregistered run fails closed with audited `budget_context_rejected` | `test_recovery_rejects_unregistered_run_fail_closed` |
| Missing invocation context fails closed before any model/tool work | `test_missing_invocation_context_fails_closed_before_any_work` |
| Missing principal fails closed before any model/tool work | `test_missing_principal_fails_closed_before_any_work` |
| Multi-run concurrency on the shared tenant pool + tenant exhaustion denial | `test_multi_run_concurrency_enforces_shared_tenant_budget` |
| Async symmetry (`ainvoke`, `awrap_model_call`/`awrap_tool_call`) | `test_async_guard_symmetric_reserve_settle` |
| Builder completeness: real `create_sub_agent` path carries the guard into the compiled sub-agent stack; parent+subagent model calls all guarded | `test_builder_completeness_subagent_middleware` |
| Spec injection helper (guard outermost; compiled runnables untouched) | `test_inject_budget_middleware_into_subagents_prepends_guards` |

## 4. Documented W2 limitations

1. Async guard variants call the synchronous psycopg-backed `BudgetService`
   (blocking within the event loop thread); W1 has no async service surface.
2. Estimates are harness/server-side configuration per dimension
   (`BudgetGuardMiddleware(estimates=...)`, default token estimate 512);
   resolved contexts expose zero estimates by frozen W1 design, so policy
   defaults cannot be used as pre-call estimates through the public interface.
3. `CompiledSubAgent` runnables bypass spec injection; callers must build them
   with the same guard middleware (guarded builder raises on unresolvable
   general-purpose subagent instead).
4. Streaming settlement (chunked streams) is not exercised in Phase 1; the
   guard settles on handler completion and marks UNKNOWN on interruption,
   which covers the interrupted-stream outcome class.
5. Effect-tool ordering: the guard reserves before tool dispatch (denial
   precedes any T5/T2 execution); T4 authorization for effect tools remains
   inside the tool's frozen boundary, unchanged.

`git diff --check` is clean; no Agno/W4/T2/T3/T4/T5 semantics or files were
modified.

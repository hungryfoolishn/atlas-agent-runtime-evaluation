# T6 Formal Preflight W2 — DeepAgents/LangGraph Runtime Independent Audit (W2 Auditor)

- **Auditor**: T6 Formal Preflight W2 — independent auditor
- **Branch**: `codex/t6-formal-preflight-w2-deepagents-audit`
- **Base**: `b486826` (`docs(t6): establish formal preflight baseline`)
- **Date**: 2026-12-14
- **Scope**: real DeepAgents/LangGraph budget integration only —
  `src/atlas_eval/budget_integration.py`, `src/atlas_eval/adapters/deepagents_langgraph.py`,
  `tests/test_t6_deepagents_budget.py`, `tests/test_t6_phase1_integration.py`, plus 7 new
  audit-only probes in `tests/audit_t6_w2_deepagents_probes.py`.
- **Runtime code modified**: none. Only audit deliverables (this report, evidence JSON/log)
  and audit-only tests were added.

## 1. Method

All evidence is from the real runtime path: a real compiled DeepAgents graph
(`build_deepagents_graph`, deepagents 0.7.47 on langchain 1.5.3 / langgraph 1.3.1) with the
real `wrap_model_call` / `wrap_tool_call` budget guard middleware, over real PostgreSQL
(`atlas_eval_test`). Only the provider boundary is scripted (LangChain `BaseChatModel`
with deterministic, checkpoint-replay-stable plans). No formal batch and no full regression
were run.

Environment: Python 3.11.9, deepagents 0.7.47, langchain 1.5.3, langgraph 1.3.1,
psycopg 3.3.10, PostgreSQL server 16.16.

## 2. Test commands and results (exact)

```
set ATLAS_EVAL_PG_DSN=postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test
set PYTHONPATH=<worktree>\src
D:\all\pythoncode\atlas-agent-runtime-evaluation\.venv\Scripts\pytest.exe ^
  tests/test_t6_deepagents_budget.py tests/test_t6_phase1_integration.py
  -> 29 passed in 11.39s   (baseline run)

... pytest.exe tests/audit_t6_w2_deepagents_probes.py
  -> 7 passed in 3.29s     (audit-only probes)

... pytest.exe tests/test_t6_deepagents_budget.py tests/test_t6_phase1_integration.py ^
    tests/audit_t6_w2_deepagents_probes.py -v --tb=short
  -> 36 passed in 13.81s   (final recorded run)
```

Full verbose output: `docs/t6/formal-preflight/evidence/W2_deepagents_audit_pytest.log`.

## 3. Verification matrix

| Audit item | Verdict | Evidence |
|---|---|---|
| Root model-call coverage via `wrap_model_call` | PASS | `budget_integration.py:519-547`; `test_positive_model_and_tool_calls_reserve_and_settle_provider_usage` (2 model_call reservations, provider_report token settlement); provider call count asserted (exhaustion test: `model.calls == 1`) |
| Sub-agent model-call coverage | PASS | `test_builder_completeness_subagent_middleware` (real `create_sub_agent` path; 3 model_call reservations incl. sub-agent on the same budget); audit probe `test_audit_subagent_tool_call_guarded` (4 model_call reservations: 2 parent + 2 sub) |
| Sub-agent middleware completeness | PASS | `deepagents_langgraph.py:50-71` (guards PREPENDED into every declarative spec); fail-closed on unresolvable provider (`:105-113`); compiled `CompiledSubAgent` specs are caller responsibility (documented W2 limitation, `test_inject_budget_middleware_into_subagents_prepends_guards`) |
| Root/sub-agent tool-call coverage via `wrap_tool_call` | PASS | `budget_integration.py:613-648`; `test_tool_budget_exhaustion_returns_structured_refusal_never_executes`; audit probe: sub-agent's own tool executed under the same guard (`lookup` execution == 1, tool_call used == 2 incl. `task`) |
| Built-in middleware tools guarded | PASS | Audit probe `test_audit_builtin_filesystem_tool_guarded`: deepagents' own `read_file` call is reserved BEFORE dispatch and settled after the outcome |
| Exhaustion before model/provider side effects | PASS | `test_model_budget_exhaustion_raises_typed_refusal_before_provider_call` (`MODEL_CALL_BUDGET_EXHAUSTED`, provider invoked only for the admitted call) |
| Exhaustion before tool side effects (T5/T2 not started) | PASS | `budget_integration.py:591-611` (structured refusal, tool never executed); `test_side_effect_denied_after_exhaustion_deepagents` (approval not consumed, no effect row/journal) |
| Retry/replay/recovery without duplicate reservations | PASS | Stable logical keys + fenced owner tokens (`budget_integration.py:121-138, 255-261, 424-434`); `test_recovery_replay_reuses_reservations_without_double_count` (UNKNOWN replay → typed `BUDGET_RECONCILIATION_REQUIRED`, verifier reconcile, replay reuses the same rows; row set identical before/after) and `test_deepagents_crash_replay_reuses_same_budget` |
| Worker restart rebinding to `(tenant_id, run_id)` | PASS | `BudgetRuntime.resolve_context` re-resolves from PostgreSQL on EVERY guarded call (`budget_integration.py:219-239`); fresh-runtime rebinding asserted (`test_deepagents_crash_replay_reuses_same_budget:1391-1393`); unregistered runs fail closed (`budget_context_rejected`) |
| Context/principal cannot be forged from model/tool args | PASS | Identity comes only from the server-issued `BudgetInvocationContext` on `request.runtime.context` (`budget_integration.py:82-96, 377-393`); principal is server-configured (`:241-253`); missing context/principal fail closed; audit probe: `tenant_id`/`run_id` smuggled inside tool args are ignored (reservations resolve under the real tenant, 0 denials); cross-tenant isolation under RLS covered by `test_cross_tenant_isolation_under_rls` |
| Async symmetric coverage | PASS | `awrap_model_call` / `awrap_tool_call` mirror sync semantics (`budget_integration.py:549-579, 650-687`); `test_async_guard_symmetric_reserve_settle`; audit probe `test_audit_async_parallel_tool_calls` (parallel async tool calls each guarded) — see finding T6FP-W2-004 for a fragility note |
| Parallel tool calls | PASS | Audit probe `test_audit_parallel_tool_calls_and_forged_args_ignored`: two tool calls in one model turn → 2 committed tool_call reservations, both executed |
| `per_tool_call` server policy on the DA path | PASS | Audit probe `test_audit_per_tool_call_dimension_enforced_on_da_path`: per-tool exhaustion → structured `PER_TOOL_CALL_BUDGET_EXHAUSTED` refusal, tool not executed (but see T6FP-W2-003) |
| T4 authorization → T6 budget → T5 approval/T2 effect ordering | **FAIL (Candidate A)** | Frozen contract `docs/t6/T6_RUNTIME_INTEGRATION_CONTRACT_V1.md` §5 requires T4 → T6 → T5/T2 for effect-class tools. The Agno path implements it (`agno_budget.py:810-832`; asserted in `test_side_effect_denied_after_exhaustion_agno:2087-2095`). The DeepAgents path has **no T4 seam at all**: `wrap_tool_call` reserves budget (`:613-648`) before any tool-internal authorization, and the DA effect test wires a refund tool with **no** `authorize_tool_call` (`test_t6_phase1_integration.py:694-722, 2003-2046`) — see finding T6FP-W2-001 |

## 4. Findings

### T6FP-W2-001 — DeepAgents path has no T4 authorization before the T6 budget seam (frozen order violated / not implemented)

- **Severity**: High
- **Blocking**: YES — formal preflight gate item; the frozen runtime integration contract §5 is not satisfied for Candidate A.
- **Evidence**:
  - `docs/t6/T6_RUNTIME_INTEGRATION_CONTRACT_V1.md` §5 (frozen order: T4 → T6 budget → T5/T2 for effect-class tools).
  - `src/atlas_eval/budget_integration.py:613-648` (`wrap_tool_call` reserves and only then calls the tool handler — any tool-internal T4 would run AFTER T6); no authorize hook exists in the middleware (contrast `src/atlas_eval/agno_budget.py:810-832`).
  - `tests/test_t6_phase1_integration.py:694-722` (`_da_refund_tool` performs T5/T2 only), `:2003-2046` (no T4 wiring/assertion) vs `:2049-2096` (Agno asserts `authorization_decision` audit precedes tool-scope budget reservations).
- **Reproduction**: build the phase1 DA refund graph and inspect audit order — no `authorization_decision` audit exists on the DeepAgents path; the tool-scope `budget_reserved` audit precedes any authorization (there is none). Verified by code path analysis + the phase1 suite (Agno asserts the order, DeepAgents does not).
- **Impact**: on the DeepAgents runtime, budget is consumed (and denials occur) before authorization, so unauthorized effect-class attempts consume tool/token budget (Agno charges nothing for them), and the required T4 → T6 → T5/T2 ordering cannot be demonstrated for Candidate A. Any denial inside the tool after reservation also contributes to T6FP-W2-003 hold leakage.
- **Recommendation**: mirror the Agno design: add an `authorize(tool_id, args)` hook to `BudgetGuardMiddleware` invoked after `_scope`/`resolve_context` but BEFORE `_reserve` in both `wrap_tool_call` and `awrap_tool_call` (or install an AuthorizationMiddleware ordered outermost on the tool seam), and add a DeepAgents integration test asserting `min(auth audit id) < min(tool-scope budget_reserved audit id)`.

### T6FP-W2-002 — Model-seam logical key is message-content-only: distinct invocations with identical messages replay a committed reservation and the provider call is uncounted

- **Severity**: Medium
- **Blocking**: No (metering-completeness gap; no over-admission, but "every model call is budgeted" is not fully true)
- **Evidence**:
  - `src/atlas_eval/budget_integration.py:121-138` (`_message_identity_digest` hashes messages only — no invocation nonce/thread id), `:523` (model logical key).
  - `src/atlas_eval/budget.py:1598-1640` (idempotent reserve returns the existing COMMITTED reservation with no headroom re-check), `budget.py:1750-1751` + `_replay_settlement` (replay settlement with identical payload silently accepted).
  - Audit probe: `tests/audit_t6_w2_deepagents_probes.py::test_audit_distinct_invocation_identical_messages_reuses_reservation` (committed as evidence): two `runtime.invoke` calls on the SAME run with identical input on fresh threads → `model.calls == 2` but exactly ONE model_call/token reservation, `used_amount == 1`.
- **Reproduction**: command above (audit probe). Second invocation returns "done-b" while consuming no budget.
- **Impact**: any re-invocation of a run with identical message content on a fresh thread (controller retry with a new thread, repeated identical sub-agent task) executes a provider call that consumes zero budget — repeatable budget-undercounting for model/token dimensions. Checkpoint replay (the intended case) is unaffected.
- **Recommendation**: mix a server-issued per-invocation nonce (or thread_id + graph invocation id) into the model-seam logical key while keeping the checkpoint-replay property (e.g., derive the nonce once per graph invocation from the checkpoint thread id, or scope replay-reuse strictly to checkpoint-resumed invocations).

### T6FP-W2-003 — Denials leak RESERVED holds from earlier dimensions of a multi-dimension reserve (both seams)

- **Severity**: Medium
- **Blocking**: No (fail-closed direction: no over-admission; but post-denial headroom pollution and eventual estimate-commit of calls that never ran)
- **Evidence**:
  - `src/atlas_eval/budget_integration.py:395-445` (`_reserve` loops dimensions; no cleanup of already-created reservations when a later dimension raises), `:637-638` (tool refusal returned after partial reserve), `:519-534` (model seam `_reserve` failure propagates uncaught).
  - Audit probes (committed as evidence): `test_audit_per_tool_call_dimension_enforced_on_da_path` asserts `tool_call` statuses `["COMMITTED", "RESERVED"]` — the refused second call leaked its `tool_call` hold; `test_audit_partial_dimension_reservation_leak_on_exhaustion` asserts model_call statuses `["COMMITTED", "RESERVED"]` — the token-denied second model call left its `model_call` hold RESERVED.
- **Reproduction**: run the two audit probes (`pytest tests/audit_t6_w2_deepagents_probes.py -k "per_tool_call or partial_dimension"`).
- **Impact**: after a denial, leaked RESERVED holds keep occupying run/tenant headroom until owner-TTL expiry plus verifier reclaim/sweep; sweep then commits UNKNOWN holds at estimate, i.e., budget is consumed for calls that never executed. Repeated denials can starve a run's budget without any provider/tool work.
- **Recommendation**: in `_reserve`, on failure of dimension N, mark dimensions 1..N-1 UNKNOWN (`unknown_keep_estimate`) or release them when the caller declines; at minimum document the intended sweep behavior and bound the owner TTL for guard-created holds.

### T6FP-W2-004 — Async guarded path shares one thread-local psycopg connection across coroutines (safe today, fragile)

- **Severity**: Low
- **Blocking**: No
- **Evidence**: `src/atlas_eval/budget_integration.py:201, 210-217` (`threading.local` service; one connection per thread); async guards run on the event-loop thread, so all coroutines of one runtime share one `BudgetService` connection. Audit probe `test_audit_async_parallel_tool_calls` PASSES (parallel async tool calls each reserved/settled) because the guard's DB work is fully synchronous between awaits, so transactions cannot interleave.
- **Reproduction**: audit probe (passes today).
- **Impact**: currently none; any future `await` inside `reserve`/`settle`/`resolve_context` (or a psycopg async migration) would interleave transactions on the shared connection and corrupt budget state.
- **Recommendation**: document the invariant "guard DB work must remain fully synchronous" in `BudgetRuntime`, or key services per async task (e.g., `contextvars.ContextVar`) instead of per thread.

### T6FP-W2-005 — Generic `tool_call` reservations carry no tool identity (`tool_id=None`) in rows, audit events and audit payload

- **Severity**: Low
- **Blocking**: No
- **Evidence**: `src/atlas_eval/budget_integration.py:414-415` (`effective_tool = tool_id if dimension == "per_tool_call" else None`, passed to `service.reserve` as `tool_id`), so `tool_call` dimension rows have `tool_id=None`; `budget.py` `budget_reserved` audit payload includes `dimension` but not `tool_id`. Audit probe `test_audit_subagent_tool_call_guarded` asserts the observed `tool_id=None` on `tool_call` rows.
- **Reproduction**: audit probe; or inspect any `tool_call` reservation row produced by the formal suites.
- **Impact**: persisted per-tool cost attribution exists only when a `per_tool_call` policy is configured; forensic/chargeback analysis of generic tool usage must rely on non-persisted in-process events (`BudgetRuntime.events`).
- **Recommendation**: persist the raw `tool_id` on `tool_call`-dimension reservations/audit payloads (as metadata only; admission stays dimension-scoped).

## 5. Positive verifications (no finding)

- Denial-before-side-effect is strict on both seams: provider invoked only for admitted calls; tools never execute after a budget refusal; T5 approval and T2 effect journal are untouched after a tool-seam denial.
- No duplicate reservations on retry/replay/recovery: replayed UNKNOWN → typed `BUDGET_RECONCILIATION_REQUIRED`; verifier reconciliation then lets the replay complete against the SAME rows (identical row sets before/after).
- Fail-closed identity: missing invocation context, invalid tenant/run, unregistered run and missing principal all refuse before any reservation/provider/tool work.
- Cross-tenant isolation under RLS and shared tenant budget across concurrent workers/runtimes are enforced.
- Token metering never settles as zero: `provider_report` when usage metadata exists, `estimate_fallback` otherwise (never fabricated from model/tool data).
- Budget guard never consumes approvals or claims effects; it wraps the tool boundary only.

## 6. Audit-only artifacts added

- `tests/audit_t6_w2_deepagents_probes.py` — 7 audit-only runtime probes (no production code touched).
- `docs/t6/formal-preflight/evidence/W2_deepagents_audit_evidence.json` — machine-readable findings + run results.
- `docs/t6/formal-preflight/evidence/W2_deepagents_audit_pytest.log` — full verbose pytest output of the final run.

## 7. Verdict

The real DeepAgents/LangGraph budget integration is substantively correct for model/tool
call coverage, exhaustion-before-side-effects, replay/recovery dedup, worker-restart
rebinding, identity fail-closure, async symmetry and parallel/nested tool calls. However,
formal-preflight sign-off for the DeepAgents runtime is **blocked** by
T6FP-W2-001 (missing T4 authorization before the budget seam on Candidate A, violating the
frozen T4 → T6 → T5/T2 contract order). T6FP-W2-002 (identical-message invocation
undercounting) and T6FP-W2-003 (denial hold leakage) should be fixed before the formal
batch; T6FP-W2-004/005 are advisory.

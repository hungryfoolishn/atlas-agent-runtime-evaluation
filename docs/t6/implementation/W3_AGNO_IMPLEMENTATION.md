# T6 Phase 1 W3 — Agno 3.3.2 Runtime Budget Integration (Candidate B)

Status: **IMPLEMENTED (Phase 1 W3)**. Implements the frozen Agno candidate
sections of `docs/t6/T6_RUNTIME_INTEGRATION_CONTRACT_V1.md` on top of the W1
Budget Core (`codex/t6-phase1-w1-budget-core`, merged with `--no-ff` at the
start of this window). No W1 protocol semantics were changed; DeepAgents/W4
files and T2-T5 semantics are untouched.

## 1. Scope and files

| File | Purpose |
|---|---|
| `src/atlas_eval/agno_budget.py` | Harness integration module: `BudgetGuardedModel` (model seam), `make_budget_tool_hook` / `AgnoBudgetRuntime` (tool seam), `build_guarded_agno_agent` (composition), `AgnoBudgetRecovery` (restart/queue-retry/affinity re-binding). |
| `tests/test_t6_agno_budget.py` | Runtime evidence suite: real `Agent.run()` / `Agent.arun()` against real PostgreSQL (`ATLAS_EVAL_PG_DSN`). Skips (explicitly) when the DSN is unreachable. |
| `docs/t6/implementation/W3_AGNO_IMPLEMENTATION.md` | This document. |

## 2. Model seam (no native model-call seam in Agno 3.3.2)

`BudgetGuardedModel` subclasses `agno.models.base.Model` and brackets the
seam methods `response`, `response_stream`, `aresponse`, `aresponse_stream`.
All other attributes and provider primitives (`invoke`, `ainvoke`,
`invoke_stream`, `ainvoke_stream`, `_parse_provider_response*`, ids, cache
configuration, retry knobs) delegate to the inner model, so Agno treats the
wrapper as the model while every call passes the budget seam.

- Composition (`build_guarded_agno_agent`) wraps the **primary model and
  EVERY fallback model** in `FallbackConfig` (`on_error`, `on_rate_limit`,
  `on_context_overflow`) — a fallback never gets raw provider access. Agno's
  `FallbackConfig.resolve_models()` deep-copies models; the wrapper's
  `__deepcopy__` shares the budget runtime (which owns the PostgreSQL
  connection) by reference and deep-copies the inner model.
- **Reserve before actual model call**: each bracketed seam call reserves
  `model_call` (actual 1, `executor_report`) and `token` under the same
  operation. The optional `retry` dimension is reserved per fallback attempt
  (attempt index >= 1) when the server policy set contains `retry`.
  Reservation is idempotent per logical key; a failed later reserve in the
  same seam releases the already-created holds (`reserve_failed_before_call`)
  because the provider call definitely never started.
- **Settle from provider usage when present**: `ModelResponse.response_usage`
  (non-stream) or accumulated `model_request_completed` / `response_usage`
  events (stream) settle `token` as `provider_report` with the observed
  token total.
- **Estimate fallback when usage is missing**: missing usage settles
  `estimate_fallback` (approximate=true, never zero).
- **UNKNOWN on interrupted/uncertain outcome**: any inner exception or
  interrupted stream (including `GeneratorExit`) transitions the holds to
  UNKNOWN via `mark_unknown` (`model_outcome_uncertain`); UNKNOWN stays until
  verifier/sweep per the frozen state machine.
- **Cache hits settle zero-cost**: the wrapper probes the inner model's own
  response cache (`cache_response` / `_get_model_cache_key` /
  `_get_cached_model_response`) before reserving; on a hit both holds settle
  `zero_cache_hit` (actual 0) and must not double-count.
- **Metering persistence failure is fail-closed**: if `BudgetService.settle`
  cannot persist, the runtime attempts a best-effort `mark_unknown` for every
  hold and then fails the run (`budget_metering_failed`); holds are never
  silently zeroed or refunded. Unresolvable RESERVED holds are reclaimed by
  the recovery job (lease sweep).

## 3. Tool seam (real Agno 3.3.2 `tool_hooks`)

`make_budget_tool_hook` builds a hook accepted by Agno 3.3.2's hook contract
(`agent`, `run_context`, `name`, `func`, `args` — matched by Agno's
`_build_hook_args` introspection; sync and async executions both use it):

1. **T4 authorization first** (`authorize(tool_id, args, run_context)`) —
   the harness composition supplies the `AuthorizationService` boundary.
2. **T6 budget reservation** (`tool_call`, plus `per_tool_call` when the
   server policy set defines one for the tool id).
3. **Guarded chain** — `next_func` performs the existing T5 approval / T2
   effect transaction exactly as before (frozen order preserved:
   T4 -> budget -> T5/T2 effects).
4. **T6 settlement** — tool holds settle `executor_report` actual 1.
   A failed execution transitions holds to UNKNOWN
   (`tool_outcome_uncertain`); the side-effect outcome is uncertain.

Denials (T4 refusal or typed `BudgetExhausted` from reservation) raise
`StopAgentRun` wrapping the typed error, which Agno re-raises from
`FunctionCall.execute` and converts into a run stop — **the underlying tool
never executes after denial**, and every denial is audited `budget_denied`
by the W1 service with the frozen public reason codes.

The budget tool hook is prepended to any user-supplied `tool_hooks`, so no
composed hook can bypass budget enforcement.

## 4. Budget identity, replay and recovery

- Budget identity is `(tenant_id, run_id)` — the server-constructed
  `BudgetContext`. Logical idempotency keys are
  `run_id|agno|<kind>|<model/tool>|<step>` (colon-free; W1 canonicalization
  adds the tenant scope). The step identity is the message count of the
  bracketed call, which Agno rebuilds identically on worker retry/replay.
  Agno's `RunOutput.run_id`, AgentOS `job_id`, attempt counters and queue
  fencing are NEVER budget identity.
- **Worker restart / queue retry / deployment affinity** re-resolve the same
  context via `BudgetService.resolve_budget_context(tenant_id, run_id)`
  (`AgnoBudgetRecovery`). The recovery job reclaims expired owner leases
  into verifier-gated UNKNOWN and lets the conservative sweep settle them;
  it never resets or refunds budget accounting.
- A replayed logical call re-reads its existing reservation (same canonical
  key) and settles idempotently — no second reservation is created.

## 5. Ordering guarantee

Frozen order is preserved structurally: the tool hook calls the T4 boundary
BEFORE any reservation; effect tools keep T5/T2 inside `next_func` (budget
settlement happens after the whole tool chain returns). Runtime evidence:
`test_tool_call_guard_reserves_settles_and_orders_t4_before_budget` asserts
the T4 `authorization_decision` audit id precedes the tool-scope
`budget_reserved` audit ids; `test_t4_denial_stops_run_and_never_reserves_budget`
asserts a T4 denial leaves zero budget reservations/audits.

## 6. Runtime test evidence (17 tests, real PG + real Agent.run)

Command:

```
ATLAS_EVAL_PG_DSN=postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test \
PYTHONPATH=<worktree>/src \
.venv/Scripts/pytest.exe tests/test_t6_agno_budget.py -q
# 17 passed
```

| Contract scenario | Test |
|---|---|
| Primary model reserve/settle with provider usage | `test_primary_model_call_reserves_and_settles_provider_usage` |
| Missing usage -> estimate fallback (never zero) | `test_missing_usage_settles_estimate_fallback_never_zero` |
| Cache hit -> `zero_cache_hit`, no double count | `test_cache_hit_settles_zero_cost_without_double_count` |
| Tool call guard + T4->budget audit ordering | `test_tool_call_guard_reserves_settles_and_orders_t4_before_budget` |
| T4 denial stops run, no budget admission | `test_t4_denial_stops_run_and_never_reserves_budget` |
| Tool budget exhaustion denies before side effects | `test_tool_budget_exhaustion_denies_before_side_effects` |
| Model exhaustion: typed denial, no fallback/retry | `test_model_budget_exhaustion_raises_typed_and_skips_fallback` |
| Token exhaustion denies before provider | `test_token_budget_exhaustion_denies_before_provider` |
| Fallback models wrapped/metered, primary UNKNOWN, retry dimension | `test_fallback_models_are_wrapped_metered_and_primary_unknown` |
| Provider failure -> UNKNOWN -> recovery sweep settles | `test_provider_failure_marks_unknown_and_recovery_sweep_settles` |
| Queue retry replays idempotently (no new reservations) | `test_queue_retry_replays_same_reservations_idempotently` |
| Worker crash: RESERVED hold -> recovery rebinds same budget id | `test_worker_crash_recovery_rebinds_same_budget_identity` |
| Metering persistence failure fails closed, keeps UNKNOWN | `test_metering_persistence_failure_fails_closed_and_keeps_unknown` |
| Missing principal fails closed + audited | `test_missing_principal_fails_closed_before_any_work` |
| Missing budget context fails closed | `test_missing_budget_context_fails_closed_before_any_work` |
| Async seam (`aresponse`) reserves/settles | `test_async_model_seam_reserves_and_settles` |
| Multi-run concurrency shares tenant budget | `test_multi_run_concurrency_shares_tenant_budget` |

All tests run REAL `Agent.run()`/`Agent.arun()` through
`build_guarded_agno_agent` and real PostgreSQL budget state; the only fault
injections are explicit metering-outage fakes for crash/metering scenarios
(documented in the tests), which exercise the fail-closed paths of the real
runtime code.

## 7. Known Phase 1 limits (contract section 8 alignment)

- The seam reservation brackets one `Model.response/stream` call; Agno runs
  its internal provider/tool loop inside that call, so the settlement uses
  the usage the seam surfaces (final/aggregate). Multi-call loops settle from
  the usage the response carries; per-provider-request metering has no native
  seam in 3.3.2.
- Step identity is the message count of the bracketed call: replay-stable for
  worker retries/queue retries of the same call. Two logically distinct calls
  with identical message counts within one run would collide on the idempotency
  key and replay (settle idempotently) rather than double-reserve — a safe,
  conservative failure mode.
- Scripted harness models emit provider usage explicitly in tests; live
  providers without usage still settle `estimate_fallback` (approximate).
- Async tool execution uses the same sync hook (Agno supports sync hooks in
  async chains); the async model seam is covered by a dedicated test.
- Agno HITL `continue_run` and team/multi-agent paths remain out of scope per
  the frozen contract; they must share the run budget if adopted.

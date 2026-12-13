# T6 Formal Preflight W3 — Agno / Metering / Cost Independent Audit

| Field | Value |
| --- | --- |
| Auditor | T6 Formal Preflight W3 (independent) |
| Branch | `codex/t6-formal-preflight-w3-agno-metering-audit` |
| Base | `b486826` (docs(t6): establish formal preflight baseline) |
| Date | 2026-12-14 |
| Agno | 3.3.2 (real dependency, verified via `importlib.metadata`) |
| PostgreSQL | 16.0, `postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test` |
| Python | 3.11.9 (`D:\all\pythoncode\atlas-agent-runtime-evaluation\.venv`) |
| Scope | `src/atlas_eval/agno_budget.py`, real Agno adapter/runtime paths, W1 usage/metering logic (`src/atlas_eval/budget.py`), related tests |
| Deliverable | This report + `evidence/W3_audit_evidence.json` + audit-only tests (`tests/audit_t6_w3_*`) |
| Runtime code changes | **None** (runtime code untouched; audit-only tests added) |

Method: source-level audit of the guarded seams against the frozen contracts
(`T6_RUNTIME_INTEGRATION_CONTRACT_V1.md`, `T6_BUDGET_PROTOCOL_V1.md`,
`T6_BUDGET_STATE_MACHINE.md`), cross-checked against the installed Agno 3.3.2
sources, then targeted real-Agno/real-PostgreSQL tests. 13 new audit-only tests
(`tests/audit_t6_w3_*`) were written to reproduce each finding or confirm each
verified-OK claim. No formal batch was run.

## 1. Verified OK (with evidence)

Every item below was confirmed by code inspection **and** a real
Agno 3.3.2 + real PostgreSQL test run (33 frozen W3 tests + 13 audit tests, all
passing — see §4).

| # | Claim | Evidence |
| --- | --- | --- |
| V1 | Primary model is wrapped in `BudgetGuardedModel`; reserve-before-call / settle-after-outcome | `agno_budget.py:884-958, 680-703`; `test_primary_model_call_reserves_and_settles_provider_usage` |
| V2 | **Every** fallback model in `FallbackConfig` (on_error / on_rate_limit / on_context_overflow) is wrapped with an attempt index and reserves the `retry` dimension exactly once; failed primary stays UNKNOWN, fallback settles `provider_report` | `agno_budget.py:917-948`; `test_fallback_models_are_wrapped_metered_and_primary_unknown` (token ledger 512 + 21 = 533) |
| V3 | Sync seam (Agent.run) | `agno_budget.py:680-703`; frozen suite |
| V4 | Async seam (Agent.arun) | `agno_budget.py:738-761`; `test_async_model_seam_reserves_and_settles` |
| V5 | Stream seams implemented (sync + async) | `agno_budget.py:705-734, 763-792`; audit tests T6FP-W3-004/005 drive them for the first time |
| V6 | Tool hook order: T4 authorization first, then budget reservation, then guarded chain; denial raises `StopAgentRun` before any reservation; the tool never executes | `agno_budget.py:800-871`; `test_tool_call_guard_reserves_settles_and_orders_t4_before_budget`, `test_t4_denial_stops_run_and_never_reserves_budget`, `test_tool_budget_exhaustion_denies_before_side_effects` |
| V7 | Budget exhaustion raises typed `BudgetExhausted` before the provider call and is not catchable as `ModelProviderError`; no fallback/retry triggered | `test_model_budget_exhaustion_raises_typed_and_skips_fallback`, `test_token_budget_exhaustion_denies_before_provider` |
| V8 | Missing usage settles `estimate_fallback` (approximate=true), never zero; provider/executor reports without `actual_amount` are refused (`budget_missing_usage`) | `budget.py:1791-1805`; `test_missing_usage_settles_estimate_fallback_never_zero` |
| V9 | Cache hits settle `zero_cache_hit`, no double-count | `agno_budget.py:647-667, 684-692`; `test_cache_hit_settles_zero_cost_without_double_count` |
| V10 | Provider failure → `UNKNOWN` (`unknown_keep_estimate`); recovery re-resolves the same `(tenant_id, run_id)` budget; reclaim→sweep commits at estimate; Agno job/worker ids never budget identity | `test_provider_failure_marks_unknown_and_recovery_sweep_settles`, `test_worker_crash_recovery_rebinds_same_budget_identity`, `test_agno_worker_crash_recovery_reuses_same_budget` |
| V11 | Queue retry replays the same idempotency keys: no second reservation, no second `budget_reserved` audit; replayed call executes idempotently | `test_queue_retry_replays_same_reservations_idempotently`; `test_agno_queue_retry_and_fallback_do_not_double_count` (but see T6FP-W3-001) |
| V12 | Successful provider call + failed usage persistence fails closed (`budget_metering_failed`); best-effort UNKNOWN keeps the estimate; nothing zeroed; sweep bounded | `agno_budget.py:508-545`; `test_metering_persistence_failure_fails_closed_and_keeps_unknown`; `test_metering_persistence_failure_fails_closed_both_runtimes` |
| V13 | UNKNOWN reconciliation: verifier `reconcile` (confirmed_consumed / confirmed_not_executed / inconclusive) and conservative sweep; no generic UNKNOWN→RESERVED; nothing silently zeroed | `budget.py:2047-2534`; `test_unknown_reconciliation_paths`, `test_conservative_sweep_commits_expired_unknown_at_estimate`, `test_expired_lease_reclaim_goes_through_unknown` |
| V14 | ESTIMATED vs PROVIDER_REPORTED distinction exists via frozen `measurement_source` + `approximate` flag | `budget.py:101-112, 1784-1852`; `test_provider_reported_and_estimate_fallback_usage_both_runtimes` (caveat: T6FP-W3-003) |
| V15 | Fail-closed preconditions: missing principal/context rejected before any work, audited `budget_context_rejected` | `agno_budget.py:212-229`; `test_missing_principal_fails_closed_before_any_work`, `test_missing_budget_context_fails_closed_before_any_work` |
| V16 | Guarded models may not be nested; fallback deepcopy keeps the budget runtime by reference so `FallbackConfig.resolve_models()` cannot strip the guard | `agno_budget.py:597-601, 618-632` vs `agno/models/fallback.py:48-68` |
| V17 | Raw `PostgresDb` rejected in the guarded builder | `agno_budget.py:912-915` |

## 2. Findings

Summary (severity → blocking):

| ID | Severity | Title | Blocking |
| --- | --- | --- | --- |
| T6FP-W3-001 | HIGH | Same-count distinct invocation identity conflation | Blocking for formal per-call metering claims |
| T6FP-W3-004 | HIGH | Streaming usage double-counted 2x (sync, async, structured output) | Blocking for streaming-mode evidence |
| T6FP-W3-007 | MEDIUM | `parser_model` / `output_model` bypass the guarded seam | Blocking for structured-output scenarios |
| T6FP-W3-008 | MEDIUM | `StopAgentRun` from the guarded chain leaks a RESERVED tool hold | Not blocking (conservative, sweep-bounded) |
| T6FP-W3-005 | MEDIUM | Zero streaming coverage in frozen suites | Blocking before formal streaming claims |
| T6FP-W3-002 | LOW | Malformed usage: untyped post-provider failure | Not blocking |
| T6FP-W3-003 | LOW | Partial usage settled as exact PROVIDER_REPORTED | Not blocking |
| T6FP-W3-006 | INFO | Cost interface design-only; NOT_VERIFIABLE without price catalog | Blocking only for real-cost claims |

### T6FP-W3-001 — Same-count distinct invocation identity conflation (HIGH)

- **Evidence**: `agno_budget.py:73-81` (`_step_identity` = message count only),
  `:636-645` (`_call_identity` = `(ctx.run_id, message count)`), `:295-318`
  (idempotency keys), `budget.py:1893-1902` (`budget_usage_conflict`);
  `tests/audit_t6_w3_identity_usage_edges.py:208, 243`.
- **Reproduction** (real Agno + real PG): two distinct `Agent.run()`
  invocations under one `(tenant_id, run_id)` with the same model and the same
  message count.
  - Identical usage (33): the second provider call **really executes**
    (`invoke_count==1`) but is silently replayed against the first
    reservation — one token reservation, actual stays 33, `approximate=false`,
    **no marker** that a second real call went unmetered.
  - Different usage (77): the second provider call completes, then settlement
    raises `budget_usage_conflict` and the run fails — the 77 tokens are lost.
- **Impact**: a queue-retry replay and a genuinely new invocation are
  indistinguishable by the design key. Per-call accounting (model_call counts,
  token usage) is unreliable for distinct same-count calls; evidence can
  silently under-count or fail closed for the wrong reason.
- **Recommendation**: make the step identity invocation-unique using
  server-side state — a harness-issued per-`(tenant, run)` ordinal persisted
  by the controller/worker, or a content digest of the bracketed messages —
  and resolve queue-retry replay via an explicit replay token from the queue
  envelope. Agno job ids must remain excluded (frozen contract §7).
- **Blocking**: yes for formal per-call metering claims; aggregate smoke
  evidence and the frozen suites are unaffected.

### T6FP-W3-004 — Streaming usage double-counted 2x (HIGH)

- **Evidence**: `agno_budget.py:705-734` (sync stream sums `_event_usage`
  across **all** events), `:763-792` (async, same), `:116-131`
  (`_event_usage`); Agno 3.3.2: `models/base.py:1513, 1521-1530` (base
  `response_stream` yields the per-iteration `ModelResponse` **and** a
  `model_request_completed` event carrying the same metrics),
  `models/base.py:1951-2054` + `models/response.py:174`
  (`ModelResponse.tool_calls` defaults to `[]`, so `_populate_stream_data`
  yields **every** delta, including usage-only deltas),
  `models/openai/chat.py:1021` (OpenAI sets `response_usage` on the stream
  delta), `agent/_response.py:1042-1045` (structured output forces
  `stream_model_response=False` → non-streamed `ModelResponse` with
  `response_usage` plus the completed event).
- **Reproduction** (audit tests, real Agno + real PG):
  - `tests/audit_t6_w3_streaming.py:241` — sync stream, provider used 40
    tokens → token settled **80**, `provider_report`, `approximate=false`.
  - `:262` — async stream, 25 → settled **50**.
  - `:288` — structured output stream, 40 → settled **80** (even with no
    usage deltas).
- **Impact**: any streaming run whose provider sends usage on deltas (OpenAI
  chat does; most providers do) is charged exactly 2x, marked as exact
  provider-reported measurement. Consequences: premature
  `TOKEN_BUDGET_EXHAUSTED` denials and invalid streaming metering evidence.
  Fail-closed direction, but the measurement is wrong.
- **Recommendation**: count usage from exactly one authority per inner model
  iteration — e.g., key on `model_request_started`/`model_request_completed`
  pairs and take the completed event only, or accumulate delta usage and skip
  completed events. Promote a usage-bearing streaming settlement test into the
  frozen suite (see T6FP-W3-005).
- **Blocking**: yes for streaming-mode budget/metering evidence.

### T6FP-W3-005 — Zero streaming coverage in the frozen suites (MEDIUM)

- **Evidence**: grep of `tests/` for `stream=True|invoke_stream|response_stream`
  outside the new audit files: no hits; contract §3 Candidate B requires
  wrapping `response_stream` + async variants; audit tests
  `tests/audit_t6_w3_streaming.py:221-380` provide first coverage.
- **Impact**: T6FP-W3-004 shipped undetected. Interrupted-stream behavior was
  confirmed correct by this audit only (UNKNOWN keep estimate; sweep commits
  estimate; never zero — sync and async positive controls pass).
- **Recommendation**: promote streaming success (estimate + provider paths),
  streaming interruption (sync/async), and a double-count regression test into
  the frozen suite before any formal streaming runs.
- **Blocking**: not blocking for current evidence; blocking before formal
  streaming claims.

### T6FP-W3-007 — `parser_model` / `output_model` bypass the guarded seam (MEDIUM)

- **Evidence**: `agno_budget.py:884-958` wraps only `model` and the
  fallback lists; Agno `agent/agent.py:325-331, 505-511, 688-694` accepts
  `parser_model` / `output_model` as separate `Model` instances and
  `agent/_response.py:370, 418, 473, 541, 592, 637, 673, 718` invokes them
  directly; `tests/audit_t6_w3_cost_and_gaps.py:331` shows the parser model
  executing a real provider call with **zero** reservations.
- **Reproduction**: `build_guarded_agno_agent(model=..., parser_model=raw,
  output_schema=Answer)`; run the agent; the parser model consumes provider
  tokens with no reservation, metering, or budget enforcement.
- **Impact**: un-metered, unguarded provider consumption through
  structured-output paths (no budget, no exhaustion, no audit). This is the
  Agno analog of the Candidate A sub-agent completeness gap the contract
  explicitly forbids (§8.2).
- **Recommendation**: wrap `parser_model` / `output_model` (when `Model`
  instances) with roles `parser` / `output-model`; resolve string models the
  way Agno does and wrap the result; add a builder-completeness test mirroring
  the Candidate A sub-agent test.
- **Blocking**: for structured-output / parser-model scenarios; current
  harness scenarios do not use them.

### T6FP-W3-008 — `StopAgentRun` from the guarded chain leaks a RESERVED tool hold (MEDIUM)

- **Evidence**: `agno_budget.py:859-866` — `StopAgentRun` raised by the
  guarded chain (e.g., a T5 approval denial inside `next_func`) is re-raised
  **without** `fail_tool_call`/settle/release; Agno
  `tools/function.py:2813-2830` re-raises `AgentRunException` → graceful stop;
  `tests/audit_t6_w3_cost_and_gaps.py:365` — tool never executes, hold stays
  `RESERVED` until lease expiry, then the sweep commits it at estimate
  (`approximate=true`).
- **Impact**: a denial inside the chain becomes a phantom charge after sweep
  and the hold occupies the concurrency pool until expiry. Never refunds or
  zeroes — the fail-closed direction is preserved.
- **Recommendation**: in the budget hook, treat a `StopAgentRun` escaping
  `func` as "tool not executed": `release` (owner_release, audited) or mark
  UNKNOWN, then re-raise. Keep `BudgetExhausted` handling unchanged.
- **Blocking**: no; fix before formal tool-heavy runs.

### T6FP-W3-002 — Malformed usage: untyped post-provider failure (LOW)

- **Evidence**: `agno_budget.py:85-95` (`int()` parse unguarded),
  `:680-703`; `tests/audit_t6_w3_identity_usage_edges.py:278`.
- **Reproduction**: `MessageMetrics(total_tokens="not-a-number")` — Agno's own
  metrics accumulation raises `TypeError` after `invoke()` succeeded; the
  wrapper's failure path marks UNKNOWN; the recovery sweep commits the
  estimate (512). Provider consumption really happened (`invoke_count==1`).
- **Impact**: fail-closed preserved (UNKNOWN → sweep at estimate, never zero),
  but the run fails with a raw Python TypeError instead of a typed budget
  error, and the failure point is framework code rather than the metering seam.
- **Recommendation**: treat structurally invalid usage as missing
  (`estimate_fallback`, approximate) or raise typed `budget_metering_failed`
  from the seam.
- **Blocking**: no.

### T6FP-W3-003 — Partial usage settled as exact PROVIDER_REPORTED (LOW)

- **Evidence**: `agno_budget.py:85-95` (sums whatever fields exist),
  `:381-392` (any non-None total → `provider_report`, `approximate=False`);
  `tests/audit_t6_w3_identity_usage_edges.py:317`.
- **Reproduction**: metrics with `input_tokens=10`, `output_tokens=0/missing`
  → token settled `provider_report`, actual=10, `approximate=false`.
- **Impact**: a partial measurement is indistinguishable from a complete one
  in evidence; under-counting is recorded as exact.
- **Recommendation**: settle `provider_report` only when the usage object is
  structurally complete; otherwise use estimate semantics with
  `approximate=true` (or add a `partial` marker).
- **Blocking**: no.

### T6FP-W3-006 — Cost interface design-only; NOT_VERIFIABLE without a price catalog (INFO)

- **Evidence (interface verified, real PG)**:
  `budget.py:1313-1317` (cost reserve without `price_version` → refused),
  `:1809-1816` (cost settle falls back to the reservation's bound
  `price_version`), `:1615-1630` (price_version bound into the idempotency
  conflict check); `tests/audit_t6_w3_cost_and_gaps.py:270` — reserve without
  price_version refused; settle preserves the binding; replay under a
  different `price_version` → `budget_idempotency_conflict`.
- **Evidence (no wiring / no catalog)**: no `dimension="cost"` reservation
  anywhere in `src/` (neither `agno_budget.py` nor `budget_integration.py`);
  no `NOT_VERIFIABLE` marker exists anywhere in the repo;
  `docs/t6/T6_RISK_REGISTER.md:20` (T6-R06) and
  `docs/t6/T6_PREFLIGHT_FINAL_REPORT.md:77` already declare no real price
  catalog / cost meter.
- **Impact**: cost budgets are never enforced in either runtime path; token
  approximations are the only proxy; cost settlements cannot be verified.
- **Recommendation**: keep cost design-only. Any future cost claim must state
  **NOT_VERIFIABLE** until a frozen price catalog (price_version-resolved) and
  a provider cost/usage source are instrumented into the guarded seams.
- **Blocking**: only for real-cost PASS claims (already declared unavailable).

## 3. Non-blocking observations

1. Agno-internal model retries (`inner_model.retries`) run inside one guarded
   bracket (`agno/models/base.py:332-382` restarts the stream on provider
   error): intermediate failed attempts' token consumption is not metered and
   the `retry` dimension is not reserved for them — harness attempt accounting
   covers FallbackConfig attempts only.
2. Cache-hit probe precedes the inner call; a probe/lookup race could settle
   `zero_cache_hit` for a call the inner model served live (rare, bounded).
3. The raw-`PostgresDb` guard compares the exact class name
   (`type(db).__name__ == "PostgresDb"`, `agno_budget.py:912-915`); a
   differently-named `PostgresDb` subclass would bypass it.
4. `AgnoBudgetRuntime._audit` is best-effort and swallows audit failures
   (`agno_budget.py:233-262`); W1 service-level audit failures roll back state
   mutations (covered by core tests).
5. Agno skips coroutine tool hooks in the sync chain with a warning
   (`tools/function.py:2633-2639`); the sync budget hook still works in async
   chains because Agno awaits awaitable hook results
   (`tools/function.py:2947-2969`).

## 4. Test commands and results

Environment (every run):

```
ATLAS_EVAL_PG_DSN='postgresql://atlas_eval:atlas_eval@localhost:5432/atlas_eval_test'
PYTHONPATH=<worktree>\src
D:\all\pythoncode\atlas-agent-runtime-evaluation\.venv\Scripts\pytest.exe
```

| Command (from worktree root) | Result |
| --- | --- |
| `pytest.exe tests/test_t6_agno_budget.py tests/test_t6_phase1_integration.py -q` | **33 passed** in 11.25s |
| `pytest.exe tests/audit_t6_w3_identity_usage_edges.py tests/audit_t6_w3_streaming.py tests/audit_t6_w3_cost_and_gaps.py -q` | **13 passed** |
| `pytest.exe tests/test_t6_agno_budget.py tests/test_t6_phase1_integration.py tests/audit_t6_w3_identity_usage_edges.py tests/audit_t6_w3_streaming.py tests/audit_t6_w3_cost_and_gaps.py -v` | **46 passed** in 13.14s |

No full regression and no formal batch were run. All audit tests are additive
(`tests/audit_t6_w3_*`); no runtime file was modified.

## 5. Machine-readable evidence

`evidence/W3_audit_evidence.json` contains the same checklist, findings,
reproductions and command results in structured form.

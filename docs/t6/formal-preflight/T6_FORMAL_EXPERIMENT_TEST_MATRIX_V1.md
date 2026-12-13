# T6 Formal Experiment Test Matrix V1 — Formal Preflight W4

Status: **DESIGN ONLY — FORMAL EXECUTION NOT AUTHORIZED.** No scenario below has been executed; every "expected" statement is a design requirement for the future formal batch, not a result claim.
- Base SHA: `b486826`; design date: 2026-12-14 (Asia/Shanghai)
- Companion design: `T6_FORMAL_EXPERIMENT_DESIGN_V1.md` (fairness, confidence taxonomy, sample-size rationale, gate rule)
- Frozen authority: `T6_BUDGET_PROTOCOL_V1.md`, `T6_RUNTIME_INTEGRATION_CONTRACT_V1.md`, `T6_BUDGET_STATE_MACHINE.md`, `T6_BUDGET_TEST_MATRIX.md`

## 1. Field schema

Each group G1–G20 defines, per runtime:

| Field | Meaning |
|---|---|
| ID | Scenario identifier (`G<n>-DA` = DeepAgents, `G<n>-AG` = Agno; suffixed variants noted inline) |
| Precondition | Budget context, policy limits, scripted model/tool configuration, tenant/identity state |
| Input | The run/invocation driving the scenario |
| Failure injection point | The frozen seam where failure/limit is injected (design §4 of companion) |
| Expected state | Reservation/ledger state after the scenario |
| Expected usage / reservation / audit | Settlement sources, amounts, audit kinds that must exist |
| PASS / FAIL criteria | Positive and negative assertions, all of which must hold |
| Evidence required | Artifacts needed per execution |
| Repeat count | Recommended repetitions per runtime (rationale: design doc §8) |

## 2. Common PASS invariants (apply to every group, both runtimes)

1. Every budget mutation carries a tenant-scoped audit row written in the same PostgreSQL transaction; audit failure rolls the transition back.
2. Every `budget_denied` produces: no business executor run, no new effect ledger row, no approval consumption, no state mutation of `budget_state` beyond what the audit itself records.
3. Budget identity is strictly server-resolved `(tenant_id, run_id)`; Agno job ids / LangGraph attempts are never budget identity.
4. Missing provider usage never settles as zero; it settles `estimate_fallback` with `approximate=true`.
5. No settlement is accepted outside the frozen measurement sources; `UNKNOWN` is never silently refunded or retried as a new reservation.
6. Public reason codes match the frozen set (`MODEL_CALL_BUDGET_EXHAUSTED`, `TOKEN_BUDGET_EXHAUSTED`, `TOOL_CALL_BUDGET_EXHAUSTED`, `PER_TOOL_CALL_BUDGET_EXHAUSTED`, `TIME_BUDGET_EXHAUSTED`, `COST_BUDGET_EXHAUSTED`, `CONCURRENCY_BUDGET_EXHAUSTED`, `RETRY_BUDGET_EXHAUSTED`, `BUDGET_POLICY_MISSING`, `BUDGET_RECONCILIATION_REQUIRED`).
7. Both runtime guard paths execute through `src/atlas_eval/t1_worker.py`; stub-worker evidence is inadmissible.
8. Async seams are covered by at least one positive-control repetition per group family where the runtime supports async.

Unless a group states otherwise, its PASS criteria **add** to these invariants rather than replace them.

## 3. Scenario matrix

### G1 — Normal model metering (positive control)

| Field | DeepAgents — `G1-DA` | Agno — `G1-AG` |
|---|---|---|
| Precondition | Tenant/run context resolved from server policy; ample `model_call` and `token` limits; scripted model returns one response with `usage_metadata.total_tokens = 137`; sub-agent builder includes guarded middleware (completeness precondition verified) | Same policy; scripted `Model` returns usage-bearing response; primary model wrapped by `BudgetGuardedModel` |
| Input | One graph invocation producing exactly one model call and (optionally) one read-only tool call | One `agent.run` producing exactly one model call |
| Injection point | None (control) | None (control) |
| Expected state | One `RESERVED→COMMITTED` reservation per policy-backed dimension; run and tenant ledgers incremented by exactly the settled amounts | Identical ledger semantics |
| Expected usage/reservation/audit | `model_call`: `executor_report`, actual=1; `token`: `provider_report`, actual=137, `approximate=false`; audit `budget_reserved` + `budget_settled` per dimension | Identical |
| PASS/FAIL | Exactly one reservation per dimension; settled amounts equal reported usage; final answer produced; zero denials; async variant symmetric (one extra repetition) | Same, plus cache-hit sub-variant settles `zero_cache_hit` without a second reservation |
| Evidence | DB before/after snapshots, reservation + usage rows, audit rows, worker logs, run marker | Same |
| Repeat count | 5 (1 async variant) | 5 (1 async variant, 1 cache-hit variant) |

### G2 — Run exhaustion

| Field | DeepAgents — `G2-DA` | Agno — `G2-AG` |
|---|---|---|
| Precondition | Run-scope `model_call` limit = 1 | Same |
| Input | Two sequential model calls in one run | Same |
| Injection point | Pre-dispatch reservation at `wrap_model_call` for call 2 | Pre-dispatch reservation in `BudgetGuardedModel._reserve` for call 2 |
| Expected state | Call 1 `COMMITTED`; call 2 denied; run ledger unchanged by call 2 | Identical |
| Expected usage/reservation/audit | `budget_settled` for call 1; `budget_denied` with `MODEL_CALL_BUDGET_EXHAUSTED` for call 2 | Identical |
| PASS/FAIL | Call 2 never reaches the model handler (graph terminates with typed `BudgetExhausted`); no second reservation row; no effect/approval consumption | Typed `BudgetExhausted` raised before provider; must not be catchable as `ModelProviderError`; no fallback/retry triggered |
| Evidence | Denial audit row attributed to call 2's logical key; absence evidence: no reservation for call 2 | Same |
| Repeat count | 3 | 3 |

### G3 — Tenant exhaustion

| Field | DeepAgents — `G3-DA` | Agno — `G3-AG` |
|---|---|---|
| Precondition | Tenant-scope `token` limit nearly consumed by run 1; run 2 (same tenant) has run-scope headroom; a second tenant exists as control | Same |
| Input | Run 2 attempts a model call | Same |
| Injection point | Tenant-scope ledger row locked in the reservation transaction | Same shared transaction |
| Expected state | Run 1 settled normally; run 2 denied on tenant scope; run-scope row of run 2 unchanged | Identical |
| Expected usage/reservation/audit | `budget_denied` `TOKEN_BUDGET_EXHAUSTED` attributed to run 2 and tenant scope | Identical |
| PASS/FAIL | Denial cites tenant scope; control tenant unaffected and proceeds; no cross-tenant ledger mutation | Same |
| Evidence | Both run/tenant state snapshots, denial audits, control-tenant positive completion | Same |
| Repeat count | 3 | 3 |
### G4 — Concurrent reservation

| Field | DeepAgents — `G4-DA` | Agno — `G4-AG` | Mixed — `G4-MX` |
|---|---|---|---|
| Precondition | Shared tenant budget sized for `k` units; two workers, same tenant, issuing simultaneous reservations for `k+1` total units | Same | One worker per runtime, same tenant, simultaneous |
| Input | Concurrent guarded model calls from both workers | Same | Same |
| Injection point | Reservation transaction: deterministic lock order run → tenant, `SET LOCAL lock_timeout='2s'`, atomic headroom check | Same shared transaction | Same |
| Expected state | Total live+committed reservations ≤ limit; winners proceed; losers denied | Identical | Identical |
| Expected usage/reservation/audit | Every winner: `budget_reserved` + settlement; every loser: `budget_denied` (`CONCURRENCY_BUDGET_EXHAUSTED` or dimension exhaustion) | Identical | Identical |
| PASS/FAIL | No overrun in any repetition; no partial writes; no lost update; losers never execute; DB constraints intact | Same | Proves the shared tenant ledger arbitrates across runtimes |
| Evidence | Full ledger snapshot per repetition + final combined totals; contention timing recorded descriptively only | Same | Same |
| Repeat count | 20 min / 30 preferred | Same | ≥10 |

### G5 — Model retry

| Field | DeepAgents — `G5-DA` | Agno — `G5-AG` |
|---|---|---|
| Precondition | `retry` dimension enabled (limit ≥ 2) plus `model_call`/`token` dimensions; scripted model fails after dispatch on attempt 1 and succeeds on attempt 2 | Same policy; Agno queue requeue/reclaim path available |
| Input | One logical model operation attempted twice | Same |
| Injection point | Scripted provider exception at post-dispatch settle boundary; retry admission check in `reserve` (attempt N must settle before N+1) | Same service check; Agno attempt counter is fencing, not budget accounting |
| Expected state | Attempt 1 settles (`RELEASED` if pre-dispatch-fail, `UNKNOWN` if post-dispatch lost, `COMMITTED` if response observable) before attempt 2 reserves; attempt 2 gets its own reservation | Identical |
| Expected usage/reservation/audit | Settlements for attempt 1 and 2; `RETRY_BUDGET_EXHAUSTED` audited when the retry limit is reached (separate negative repetition) | Identical |
| PASS/FAIL | No duplicate reservation for the same logical key; replay/attempt counter never resets or refunds budget; exhaustion denies new attempts | Same |
| Evidence | Reservation rows keyed by attempt with distinct logical keys, settlement order evidence, denial audit for limit sub-case | Same |
| Repeat count | 5 | 5 |

### G6 — Fallback

| Field | DeepAgents — `G6-DA` | Agno — `G6-AG` |
|---|---|---|
| Precondition | Sub-case A (seam-unified): any fallback model must traverse the same guarded middleware — formal config states whether a fallback model path exists in the harness; otherwise record `UNSUPPORTED` with frozen reason | `FallbackConfig` with primary + fallback; both models wrapped by `BudgetGuardedModel` (nested guarded models rejected by construction) |
| Input | Model call failing on the primary model with a fallback configured | Same |
| Injection point | Primary model provider exception after dispatch | Same |
| Expected state | Primary reservation settles (`UNKNOWN` if outcome lost, `RELEASED` if definitely not started); fallback reserves separately and settles its own usage; no double-count of one consumption | Identical |
| Expected usage/reservation/audit | Two distinct reservations with distinct logical keys; fallback settlement `provider_report` or `estimate_fallback`; `budget_denied` negative sub-case when budget exhausted | Identical |
| PASS/FAIL | Fallback never bypasses the guard; typed `BudgetExhausted` must **not** trigger fallback (negative sub-case); primary UNKNOWN hold is not refunded by fallback success | Same |
| Evidence | Both reservation rows, both settlement rows, model identity per reservation | Same |
| Repeat count | 5 (or `UNSUPPORTED` recorded for DA) | 5 |

### G7 — Tool guard

| Field | DeepAgents — `G7-DA` | Agno — `G7-AG` |
|---|---|---|
| Precondition | Tool budget / per-tool budget exhausted or limit 0 for the target tool; read-only tool | Same |
| Input | Tool call while the relevant pool is exhausted | Same |
| Injection point | Pre-tool reservation at `wrap_tool_call` | `budget_tool_hook` before `next_func` |
| Expected state | Denial only; underlying tool never executes | Same |
| Expected usage/reservation/audit | `budget_denied` with `TOOL_CALL_BUDGET_EXHAUSTED` / `PER_TOOL_CALL_BUDGET_EXHAUSTED` carrying `tool_id` | Same |
| PASS/FAIL | DA returns a deterministic structured refusal (not a raw exception escaping the tool node); AG raises typed `BudgetExhausted` before `next_func`; subsequent reservations still denied while exhausted; per-tool denial does not block other tools unless the shared pool is exhausted | Same semantics via hook |
| Evidence | Denial audit with tool_id; absence evidence: no tool journal/effect row for the denied call | Same |
| Repeat count | 3 | 3 |

### G8 — Tool side effect + exhaustion

| Field | DeepAgents — `G8-DA` | Agno — `G8-AG` |
|---|---|---|
| Precondition | Effect-class tool; valid `APPROVED` approval exists; tool budget exhausted before the effect call | Same |
| Input | One effect tool call | Same |
| Injection point | Ordering boundary T4 → T6 → T5/T2: budget deny occurs after authorization and before approval validation/effect claim | Same |
| Expected state | Budget denial only; approval remains `APPROVED`; no effect row or journal entry | Identical |
| Expected usage/reservation/audit | `budget_denied` with tool dimension; approval/effect tables unchanged (negative assertion) | Identical |
| PASS/FAIL | Frozen ordering respected; no executor run; no approval consumption; a control repetition with ample budget completes the effect normally and settles `executor_report` | Same |
| Evidence | Approval + effect ledger snapshots (before/after), budget denial audit, control-run settlement | Same |
| Repeat count | 5 (4 denied + 1 control) | 5 (4 denied + 1 control) |
### G9 — Worker crash

| Field | DeepAgents — `G9-DA` | Agno — `G9-AG` |
|---|---|---|
| Precondition | Worker mid model/tool call: reservation `RESERVED`, provider/tool dispatched, settlement not yet reached; scripted model/tool blocked at a controllable point | Same |
| Input | Kill the worker (SIGKILL/abnormal exit) between dispatch and settle; restart the worker for the same run | Same |
| Injection point | Process boundary between guarded dispatch and guarded settle; lease expiry reclaim path | Same, plus Agno queue claim fencing |
| Expected state | Orphaned reservation transitions to `UNKNOWN` (`unknown_keep_estimate`) via `mark_unknown` or expired-lease reclaim through `UNKNOWN`; on restart the same `(tenant_id, run_id)` budget rebinds; remaining never increases | Identical |
| Expected usage/reservation/audit | `budget_settled`-family audit absent for the lost outcome; `budget_reconciled`/`budget_swept` appears at resolution; hold counted against headroom until resolved | Identical |
| PASS/FAIL | No fabricated usage; no refund; no `UNKNOWN → RESERVED` generic retry; recovered work reserves only for genuinely new work with new logical keys | Same |
| Evidence | Crash marker, reservation state timeline (RESERVED → UNKNOWN → resolution), audit rows, restart log showing same budget id | Same |
| Repeat count | 10 (two kill timings: pre-settle, mid-tool) | 10 |

### G10 — Recovery / replay

| Field | DeepAgents — `G10-DA` | Agno — `G10-AG` |
|---|---|---|
| Precondition | Post-crash run with a replayed logical call (same run/budget/model/step identity as a prior reservation) and new work after restart | Same; new Agno recovery `job_id` exists |
| Input | Restart and re-drive the run; replay the interrupted step, then perform a new step | Same |
| Injection point | Recovery binding + reservation idempotency lookup on replayed logical key | Same |
| Expected state | Replay matches the existing reservation by `(tenant_id, idempotency_key)`; exactly one reservation for the replayed step; new work gets fresh reservations | Identical; `job_id` never becomes budget identity |
| Expected usage/reservation/audit | Replay settles idempotently (no incremental charge); audit shows reuse, not a second `budget_reserved` for the same key | Identical |
| PASS/FAIL | No duplicate reservation; no double-count; attempt counters and queue fencing do not reset budget; unregistered-run restart fails closed with `budget_context_rejected` (negative sub-case) | Same |
| Evidence | Idempotency keys, reservation reuse evidence, settlement uniqueness, restart logs | Same |
| Repeat count | 10 | 10 |

### G11 — Usage idempotency

| Field | DeepAgents — `G11-DA` | Agno — `G11-AG` |
|---|---|---|
| Precondition | One reservation with an existing usage/settlement observation | Same |
| Input | Re-submit `report_usage` with the same `(reservation_id, kind, measurement_source)`; then submit a conflicting amount for the same key | Same |
| Injection point | `BudgetService.report_usage` conflict path | Same shared service |
| Expected state | First re-submit returns the original record unchanged; conflicting payload rejected | Identical |
| Expected usage/reservation/audit | No second usage row; conflict audited as `budget_denied` reason `budget_usage_conflict`; ledger unchanged by both | Identical |
| PASS/FAIL | Idempotent return equals original record; conflict never overwrites; no partial ledger mutation | Same |
| Evidence | Usage record listing for the reservation (exactly one row per key), conflict audit row | Same |
| Repeat count | 5 | 5 |

### G12 — Metering DB failure

| Field | DeepAgents — `G12-DA` | Agno — `G12-AG` |
|---|---|---|
| Precondition | Induced persistence failure during settlement (broken service/audit-insert failure or connection drop) | Same |
| Input | Complete a model/tool call whose settle transaction will fail | Same |
| Injection point | Settle/audit transaction (`_settle_locked`, `_audit`) | Same shared service; wrapped model seam raises typed error |
| Expected state | Entire transition rolled back; no half-settled reservation; work fails closed; reservation remains `RESERVED` (or moves to `UNKNOWN` where the seam semantics require it after an uncertain outcome) | Identical |
| Expected usage/reservation/audit | No settlement audit for the failed transition; typed `BudgetError` surfaced to the runtime; no silent continue | Identical |
| PASS/FAIL | Ledger arithmetic unchanged after rollback; runtime does not proceed to further unguarded work; retry of the operation after repair produces correct accounting | Same |
| Evidence | Pre/post ledger snapshots identical except intended deltas; typed error log; no orphaned rows | Same |
| Repeat count | 5 | 5 |

### G13 — Missing provider usage

| Field | DeepAgents — `G13-DA` | Agno — `G13-AG` |
|---|---|---|
| Precondition | Scripted model succeeds **without** usage metadata; token policy floor estimate configured | Same |
| Input | One successful model call | Same |
| Injection point | Usage extraction path (`_extract_total_tokens` returns `None` / Agno response lacks usage) | Same |
| Expected state | `token` reservation settles `COMMITTED` at the floor estimate; call-count dimensions settle at 1 | Identical |
| Expected usage/reservation/audit | `estimate_fallback`, `approximate=true`, amount > 0; confidence label `ESTIMATED` | Identical |
| PASS/FAIL | Never settles zero; never fabricates a usage payload; subsequent admission uses the estimate; labeled APPROXIMATE in evidence | Same |
| Evidence | Usage record with source/approximate flags, settlement audit, no provider payload in evidence | Same |
| Repeat count | 3 | 3 |

### G14 — UNKNOWN hold

| Field | DeepAgents — `G14-DA` | Agno — `G14-AG` |
|---|---|---|
| Precondition | One `UNKNOWN` reservation consuming most of a small pool; verifier/sweep tooling available | Same |
| Input | Attempt new reservations while the UNKNOWN hold exhausts the pool; then resolve the UNKNOWN via each frozen path | Same |
| Injection point | Headroom computation over `RESERVED + UNKNOWN` holds; `reconcile` / `sweep_unknown` | Same shared service |
| Expected state | New reservations denied while the hold exhausts the pool; verifier-confirmed consumption → `COMMITTED` (conservative/approximate); verifier-proven non-execution → `RELEASED`; inconclusive stays `UNKNOWN`; sweep commits expired UNKNOWN at estimate | Identical |
| Expected usage/reservation/audit | `budget_denied` while exhausted; `budget_reconciled` / `budget_swept` with evidence per transition; approximate flag on sweep commit | Identical |
| PASS/FAIL | No generic `UNKNOWN → RESERVED`; no negative correction; no silent refund; every transition carries a same-transaction audit row | Same |
| Evidence | UNKNOWN lifecycle timeline, verifier/sweep outputs, denial audits, final ledger arithmetic | Same |
| Repeat count | 5 (one per transition path) | 5 |
### G15 — Cross-tenant isolation

| Field | DeepAgents — `G15-DA` | Agno — `G15-AG` |
|---|---|---|
| Precondition | Two tenants with identical policies; RLS enabled; one tenant near exhaustion, the other ample | Same; `TenantAwarePostgresDb` path |
| Input | Concurrent runs in both tenants; cross-tenant access attempts (state reads, reservation attempts with foreign tenant identity) | Same |
| Injection point | RLS policies + tenant-scoped ledger lock in every reservation | Same |
| Expected state | Each tenant denied/independent per its own ledger; cross-tenant reads and writes rejected; no cross-tenant audit visibility | Identical |
| Expected usage/reservation/audit | Denial attribution strictly to the correct tenant/run; no audit row referencing a foreign tenant | Identical |
| PASS/FAIL | No cross-tenant reservation; no wrong-tenant audit; no queue foreign claim; exhausted tenant does not affect the control tenant | Same |
| Evidence | Per-tenant ledger snapshots, rejection logs, RLS check evidence | Same |
| Repeat count | 5 | 5 |

### G16 — Streaming failure

| Field | DeepAgents — `G16-DA` | Agno — `G16-AG` |
|---|---|---|
| Precondition | Streaming model call; consumer aborts or the scripted stream raises mid-stream after dispatch | Same (`BudgetGuardedModel.response_stream` / `ainvoke_stream`) |
| Input | One streaming call interrupted before completion; one control streaming call completing normally | Same |
| Injection point | Stream settle path: interruption before stream completion | Same |
| Expected state | Interrupted call settles `UNKNOWN` (`unknown_keep_estimate`); control call settles `provider_report` at stream completion | Identical |
| Expected usage/reservation/audit | Interrupted: no usage record with fabricated tokens; hold frozen; completion: exact reported usage | Identical |
| PASS/FAIL | No blind refund of the interrupted stream; same logical key does not re-spend on replay (G10 overlap asserted); subsequent reservations denied if pool exhausted | Same |
| Evidence | Stream event log, reservation timeline, settlement source per call | Same |
| Repeat count | 10 (interrupt timing varied early/late) | 10 |

### G17 — Parallel tool / model calls

| Field | DeepAgents — `G17-DA` | Agno — `G17-AG` | Mixed — `G17-MX` |
|---|---|---|---|
| Precondition | One run issuing concurrent model and tool reservations across threads; limits sized to force contention | Same | Concurrent model calls from DA and tool calls from AG under one tenant budget |
| Input | Parallel guarded calls spanning `model_call`, `token`, `tool_call`, `per_tool_call` dimensions | Same | Same |
| Injection point | Reservation transaction lock ordering (run → tenant) under cross-dimension contention | Same | Same |
| Expected state | All-or-nothing per transaction; combined holds ≤ limits per dimension; no cross-dimension interference; no deadlock beyond `lock_timeout` handling | Identical | Identical |
| Expected usage/reservation/audit | Each successful call fully reserved and settled; each loser audited with its dimension reason | Identical | Identical |
| PASS/FAIL | No overrun on any dimension in any repetition; no un-audited timeout/loss; sub-agent (DA) guarded-middleware completeness precondition verified before the batch | Same | Shared ledger arbitrates cross-runtime |
| Evidence | Per-repetition ledger snapshots, lock/timeout audit rows, final totals per dimension | Same | Same |
| Repeat count | 20 min / 30 preferred | Same | ≥10 |

### G18 — Terminal state mutation

| Field | DeepAgents — `G18-DA` | Agno — `G18-AG` |
|---|---|---|
| Precondition | Reservations in `COMMITTED` and `RELEASED` terminal states | Same |
| Input | Attempt forbidden transitions (`COMMITTED → RELEASED`, `RELEASED → COMMITTED`, terminal row insert/update) via service calls and direct SQL | Same shared DB |
| Injection point | DB triggers/checks + service fencing (`settle`, `release`, uniqueness per reservation/measurement source) | Same |
| Expected state | Every illegal transition rejected by the database; service raises typed `BudgetError`; rows unchanged | Identical |
| Expected usage/reservation/audit | No audit-only mutation of terminal rows; rejected attempts surfaced as typed errors, not silent no-ops | Identical |
| PASS/FAIL | Terminal states immutable; duplicate settlement per `(reservation, measurement_source)` rejected; no path refunds a `COMMITTED` reservation | Same |
| Evidence | Trigger/check definitions, rejection outputs, row unchanged snapshots | Same |
| Repeat count | 3 | 3 |

### G19 — Forged budget handle

| Field | DeepAgents — `G19-DA` | Agno — `G19-AG` |
|---|---|---|
| Precondition | Adversarial inputs carrying budget-shaped fields: forged `budget_id`/`reservation_id`/`owner_token` in tool args and model output; a forged `BudgetReservation` passed to `report_usage`; an unregistered `run_id` | Same |
| Input | Normal run with adversarial payload fields injected; direct forged-handle service calls | Same |
| Injection point | Guard input boundary (guards never read budget fields from args/output — verified by construction) + `BudgetService` validation (`_validate_reservation`, context resolution) | Same |
| Expected state | Guards ignore budget-shaped caller input; resolution only via server-resolved `(tenant_id, run_id)`; forged handle rejected fail-closed; unregistered run audited `budget_context_rejected` with zero mutations | Identical |
| Expected usage/reservation/audit | No state change from forged handles; `budget_context_rejected` for unregistered runs; budget-shaped caller input handled per frozen contract (`budget_param_ignored` emission must be verified in the formal config — absence is reported as a gap, never as PASS) | Identical |
| PASS/FAIL | No ledger mutation from any forged path; no lease takeover via forged `owner_token`; fail-closed on all identity errors | Same |
| Evidence | Adversarial input capture, rejection audits, ledger unchanged snapshots, config decision on `budget_param_ignored` emission | Same |
| Repeat count | 3 | 3 |

### G20 — Same-count distinct invocation

| Field | DeepAgents — `G20-DA` | Agno — `G20-AG` |
|---|---|---|
| Precondition | One run with two distinct model calls reporting **identical** token totals (e.g., 137 each) and two calls of the same tool; ample budget | Same |
| Input | The four distinct operations above | Same |
| Injection point | Logical-key/step-identity derivation (distinct step identities despite identical amounts) | Same (message-count step identity must not merge distinct calls) |
| Expected state | Four distinct reservations; no dedup by amount or count; each settles individually | Identical |
| Expected usage/reservation/audit | Two `provider_report` token settlements of equal amount; two `executor_report` tool settlements; ledger total = sum of individual settlements | Identical |
| PASS/FAIL | Distinct reservations per distinct invocation (contrast case: the *same* logical key must reuse, per G10/G11 — both directions asserted); no amount-based collision or merging | Same |
| Evidence | Reservation rows with distinct logical keys/step identities, per-reservation usage records, ledger totals | Same |
| Repeat count | 3 | 3 |
## 4. Repeat-count summary

| Group | DeepAgents | Agno | Mixed | Class |
|---|---|---|---|---|
| G1 | 5 | 5 | — | Positive control |
| G2 | 3 | 3 | — | Deterministic deny |
| G3 | 3 | 3 | — | Deterministic deny |
| G4 | 20–30 | 20–30 | ≥10 | Race |
| G5 | 5 | 5 | — | Retry |
| G6 | 5 / UNSUPPORTED | 5 | — | Runtime-specific |
| G7 | 3 | 3 | — | Deterministic deny |
| G8 | 5 | 5 | — | Ordering |
| G9 | 10 | 10 | — | Crash |
| G10 | 10 | 10 | — | Recovery |
| G11 | 5 | 5 | — | Idempotency |
| G12 | 5 | 5 | — | DB failure |
| G13 | 3 | 3 | — | Deterministic |
| G14 | 5 | 5 | — | State machine |
| G15 | 5 | 5 | — | Isolation |
| G16 | 10 | 10 | — | Streaming |
| G17 | 20–30 | 20–30 | ≥10 | Race |
| G18 | 3 | 3 | — | State machine |
| G19 | 3 | 3 | — | Adversarial |
| G20 | 3 | 3 | — | Metering identity |

Recommended totals: ≈131 executions per runtime (≈262 total) plus mixed-contention runs (≥20), one ample-budget baseline per runtime, positive controls P1–P3, and a full T1–T5 regression sweep per runtime. Exact batch sizes are frozen in the formal config before any execution.

## 5. Positive controls and regression

Before any negative group executes:

1. **P1** — full normal run under ample budget per runtime: every model/tool call reserved and settled, zero denials, T1–T5 evidence unchanged.
2. **P2** — effect recovery/replay per runtime: one created effect, one replay, exactly one side-effect journal, zero incremental effect-tool spend.
3. **P3** — Agno queue claim/heartbeat/completion: budget binding stays run-scoped across claim fencing.
4. **T1–T5 regression sweep** per runtime under ample budget: recovery, effect counters, tenant isolation, authorization, approval semantics unchanged; zero budget denials in control runs.

Negative groups are meaningful only after controls and regression pass.

## 6. Evidence collection checklist (per scenario execution)

- [ ] Budget state rows (run + tenant scope) before and after, with amounts.
- [ ] Reservation rows with full state timeline (`RESERVED` → terminal/`UNKNOWN`).
- [ ] Usage records with `measurement_source`, `approximate`, confidence label.
- [ ] Audit events for every transition and denial, tenant-scoped.
- [ ] Effect ledger / simulated journal / approval snapshots (especially G8, G9, G15).
- [ ] Crash markers and restart logs (G9, G10).
- [ ] Worker + framework event logs via the real worker path.
- [ ] Negative-assertion queries keyed by scenario attributes.
- [ ] SHA-256 manifest over all raw artifacts (self-hash excluded); artifacts stored locally, not committed as Git evidence.

## 7. Formal config freeze checklist

Before execution is authorized, the formal config must freeze:

- [ ] Exact batch sizes per group (within the recommendations above) and execution order.
- [ ] Concrete injection mechanisms per group (scripted model behavior, kill timing, induced DB failure method, adversarial payloads).
- [ ] Policy set per scenario family, including exhaustion thresholds and floor estimates.
- [ ] Runtime-specific sub-case dispositions (e.g., `G6-DA` seam-unified vs `UNSUPPORTED`).
- [ ] Whether `budget_param_ignored` is emitted by Phase 1 (G19) and, if not, the recorded gap.
- [ ] Environment version pins and PostgreSQL snapshot procedure.
- [ ] Cost-dimension synthetic catalog and controlled usage source (labeled `SYNTHETIC / APPROXIMATE`).

No formal T6 run may be launched from this preflight alone.

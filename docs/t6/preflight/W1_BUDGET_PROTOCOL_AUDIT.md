# T6 W1 — Budget & Resource Governance Protocol Audit (DB-READY)

Status: AUDIT COMPLETE (documentation-only preflight; no runtime or test changes)
Baseline: `7434e00` on `codex/t6-w1-budget`
Scope: T6 Budget & Resource Governance preflight. Inputs are `src/atlas_eval`, the
schema definitions in `src/atlas_eval/pg.py`, transaction boundaries, tests, and the
frozen T1-T5 contracts. READMEs are deliberately not used as evidence.
Method: static audit with `file:line` references. Live read-only DB inspection was
permitted but not required: every Postgres table is created by the idempotent
migration `ensure_harness_schema` (`src/atlas_eval/pg.py:241-450`), so the complete
schema surface is statically visible. No experiments were run and no state was mutated.

---

## 1. Executive summary

1. Budget enforcement exists ONLY as a legacy SQLite primitive (`BudgetGuard` +
   `run_budgets`). It is not wired into the Postgres runtime, has no server-side
   policy source, and cannot survive a Postgres deployment.
2. The Postgres harness schema contains no budget, quota, rate-limit, usage,
   cost, or accounting table of any kind (`src/atlas_eval/pg.py:241-450` creates
   `runs`, `crash_markers`, `effect_ledger`, `simulated_effect_journal`,
   `t1_events`, `t1_step_execution`, `audit_events`, `runtime_state_bindings`,
   quarantine tables, `migration_report`, `approval_requests` — nothing else).
3. The runtime has strong, reusable primitives that a Budget Protocol can build
   on: claim fencing + TTL steal (T2), three-phase transaction ownership (T2),
   server-issued SecurityContext + Run Registry recovery validation (T3), frozen
   layered authorization L1-L6 (T4), and a row-locked, versioned approval state
   machine with `policy_version` traceability (T5).
4. The T6 TEST_PLAN requirements (`docs/TEST_PLAN.md:114-125`) are currently
   unimplemented in the live runtime: there is no server-side limit check, no
   stable exhaustion reason code wired to run state, no retry/restart-safe run
   budget, and no budget audit trail.
5. Two "budget" symbols exist but are dead code in the current runtime:
   `RunStatus.BUDGET_EXCEEDED` (`src/atlas_eval/models.py:16`) and
   `CrashPoint.AFTER_BUDGET_EXCEEDED` (`src/atlas_eval/crash.py:23`) — verified
   by repository-wide grep; neither is referenced outside its definition.
6. Verdict: `T6_PREFLIGHT_REQUIRED_BEFORE_IMPLEMENTATION`. The design companion
   (`W1_BUDGET_PROTOCOL_DESIGN.md`) proposes a Postgres-native Budget Protocol;
   the risk register (`W1_BUDGET_RISK_REGISTER.md`) tracks every gap below.

---

## 2. Existing budget / quota / rate-limit / usage / cost controls

### 2.1 Legacy SQLite BudgetGuard (the ONLY budget code in the repo)

| Aspect | Evidence | Finding |
|---|---|---|
| DDL | `src/atlas_eval/store.py:45-54` — `run_budgets(run_id PK, tenant_id, max_tool_calls, max_tokens, max_runtime_seconds, tool_calls, tokens, started_at)` | Counters only; one row per run; no dimension decomposition, no reservations, no usage records |
| Create | `src/atlas_eval/security.py:134-145` — `create(context, max_tool_calls=..., max_tokens=..., max_runtime_seconds=...)` INSERTs the row | Limit values are supplied by the CALLER of `create()`, not derived from a server-side policy store. Validation only rejects negatives/zero (`security.py:136-137`) |
| Charge | `src/atlas_eval/security.py:147-169` — `BEGIN IMMEDIATE`, `SELECT ... WHERE run_id=? AND tenant_id=?`, overflow check, `UPDATE ... WHERE run_id=?` | Check-then-charge (admission and accounting in one statement pair). Refusals raise `BudgetExceeded("tool_call_budget_exceeded")` / `("token_budget_exceeded")` / `("runtime_budget_exceeded")` (`security.py:160-165`) |
| Missing budget | `security.py:156-157` raises `BudgetExceeded("budget_not_found")` | Fail-closed for charge, but there is no server-issued budget creation anywhere in the Postgres runtime |
| Time budget | `security.py:158` computes `elapsed = now - started_at` and only checks it inside `charge()` (`security.py:164-165`) | Wall-clock budget is sampled ONLY at charge time; no deadline enforcement between charges, no per-phase deadline |
| Refusal audit | none — `charge()` raises without writing an audit event | Violates TEST_PLAN T6 assertion 4 (`docs/TEST_PLAN.md:122`) |
| Run status | `models.py:16` defines `RunStatus.BUDGET_EXCEEDED` | Never referenced by runtime code; `runs.status` has no CHECK constraint (`pg.py:261-268`) and workers write `status` directly (`src/atlas_eval/worker_proc.py:224,244`; `src/atlas_eval/t1_worker.py:462,478`) |
| Crash point | `crash.py:23` defines `AFTER_BUDGET_EXCEEDED` | Defined but unused (repo-wide grep: single hit) |
| Test | `tests/test_safety_primitives.py:66-73` | Covers overflow refusal only; no concurrency, no recovery, no dual-run test |
| Deployment | SQLite only (`store.py:4,12-14,58-61`); Postgres schema has no equivalent table | Corroborated by T3 preflight: `docs/t3/preflight/W3_DATABASE_EFFECT_AUDIT.md:203-214` (DB_VERIFIED: no `approvals`/`run_budgets` in Postgres) and `docs/t3/T3_RISK_REGISTER.md:44` |

### 2.2 Rate limits

None. There is no per-interval token/tool/cost window anywhere in
`src/atlas_eval` (repo-wide keyword audit: `budget`, `quota`, `rate limit`,
`usage`, `cost`, `price` — only hits are §2.1 and prose). The only rate-like
constant is the Agno claim poll interval (`src/atlas_eval/t1_worker.py:56-57`),
which is a polling tuning constant, not governance.

### 2.3 Usage accounting / cost

None. No adapter captures provider token usage or prices:
`src/atlas_eval/adapters/agno_agentos.py`, `adapters/deepagents_langgraph.py`,
`adapters/langgraph_tenant_checkpointer.py`, and `adapters/agno_tenant_db.py`
contain no usage/token/cost accounting (keyword audit). Model behavior is
scripted, not metered (`src/atlas_eval/t1_runtime.py:738-800` builds a scripted
tool-call model). TEST_PLAN T6 assertion 5 (mark unsupported/approximate when a
candidate cannot expose token accounting, `docs/TEST_PLAN.md:123`) currently has
no implementation to satisfy.

### 2.4 Retry / recovery controls (budget-relevant)

| Control | Evidence | Budget relevance |
|---|---|---|
| Attempt-scoped step execution | `t1_step_execution` UNIQUE(run_id, step_id, attempt) (`pg.py:393-409`) | Attempts are identified but NOT budget-accounted; a recovery attempt consumes nothing |
| Durable crash markers | `pg.py:273-283` + `src/atlas_eval/crash.py:28-70` | Markers carry `operation_id` (e.g. `controller.py:141-150`) but no budget linkage |
| Recovery validation | `RunRegistry.validate_recovery` re-validates tenant/principal/roles/fingerprint/age (`src/atlas_eval/run_registry.py:671-755`); frozen flow `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:275-282` (FC-4) | Recovery preserves identity, NOT budget: a recovered attempt has no inherited quota and could re-execute a whole scenario with zero recorded spend |
| Claim TTL steal (T2) | `effect_ledger.py:305-332` (`try_steal_expired`: expired `owner_expires_at < now()`, epoch+1) and `effects/service.py:1124-1146` (`_steal_expired` audited as `effect_reclaimed`) | This is the model for a budget reservation TTL; it exists only for effects today |
| Max claim attempts | `effects/service.py:413` `MAX_CLAIM_ATTEMPTS = 8` then `EffectConcurrencyError` (`service.py:639-643`) | Bounded claim retries exist for effects only — no run/tool/model retry budget |

### 2.5 Concurrency controls (budget-relevant)

| Control | Evidence | Budget relevance |
|---|---|---|
| Effect claim fencing | owner_token + claim_epoch + owner_expires_at columns (`pg.py:308-317`); fenced transition `effect_ledger.py:334-361` filters `owner_token AND claim_epoch` | Proven single-writer pattern reusable for reservations |
| Effect state machine | `effects/service.py:34-58` (frozen transition table; no generic `UNKNOWN->PENDING`), `validate_transition` `service.py:61-79` | Template for reservation state machine |
| Three-phase transaction ownership | `service.py:397-411` (storage never commits; T1 claim / T2 terminal / T3 reconcile; executor runs outside any transaction), `_run_phase` `service.py:1449-1473` with `lock_timeout` session budget `service.py:432-435` | Direct template for reservation/settlement transactions |
| Fresh-claim atomicity | `service.py:1054-1122` — approval consumption + PENDING effect insert + audit in ONE transaction; race loss rolls back approval (`service.py:1084-1088`) | Proves the "consume quota + create row atomically" pattern is feasible |
| Session/connection discipline | EffectService exclusive connection (`service.py:441-509`, runtime wiring `t1_runtime.py:632-665`) | Budget service must adopt the same exclusive-connection rule |
| Parallel harness execution | `t2_batch_runner.py:1-12` (40-run concurrent batch; "shared-PostgreSQL concurrency safety comes from the Effect Ledger UNIQUE" constraint) and `ThreadPoolExecutor` (`t2_batch_runner.py:34,427`) | Real concurrent execution exists; any budget design must survive it |
| Approval row locks / versions | `approval.py:355-410` (`_load_for_update` FOR UPDATE; lazy row-locked expiration), version-gated UPDATE `approval.py:603-616` (approx: `_decide` block starting 556) | Row-lock + optimistic version template |
| RLS tenant isolation | `pg.py:1703-1769` (ENABLE + policy + FORCE; missing context DENIES), policy body `pg.py:1504-1508` | Budget tables must join this mechanism automatically by carrying `tenant_id` |

### 2.6 Frozen T1-T5 invariants a budget design must preserve

| Invariant | Frozen definition | Evidence |
|---|---|---|
| T1 recovery | recovery revalidates identity; interrupted steps re-executed attempt-level; workers never create runs | `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:97-114` (§2.2), `run_registry.py:671-755` |
| T2 effect idempotency | `UNIQUE (tenant_id, idempotency_key)`; PENDING/COMMITTED/UNKNOWN/REJECTED; no blind retry on UNKNOWN | `pg.py:286-301,340-372`; `service.py:607-622` (UNKNOWN raises, audited `blind_retry_refused`); reconciliation `service.py:650-745` |
| T3 tenant isolation | FORCE RLS; `tenant_id='unknown'` forbidden; runs identity immutable | `pg.py:1682-1700`, `pg.py:1637-1655`; contract `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:250-262` |
| T4 authorization | frozen L1-L6 order, server-side Tool Registry, args binding | `run_registry.py:552-665` (authorize_tool; L5 approval reserved at `:615`); `authorization.py:213-270` (normalize_tool_args), `authorization.py:306-420` (authorize_tool_call); contract `docs/t4/T4_AUTHORIZATION_CONTRACT.md:6-57` |
| T5 approval | server-side lifecycle; consumption bound to effect creation in one transaction; `policy_version` frozen per request | `docs/t5/T5_APPROVAL_CONTRACT.md:19,29,69-78`; state machine `docs/t5/T5_APPROVAL_STATE_MACHINE.md:24-42`; DDL `pg.py:1832-1960` (status CHECK `:1871-1884`, immutability + version trigger `:1901-1960`) |

---

## 3. Gap register (audit findings, severity-ranked)

| # | Gap | Severity | Evidence | Impact on T6 |
|---|---|---|---|---|
| G1 | No Postgres budget persistence or enforcement; `BudgetGuard`/`run_budgets` are SQLite-only and unwired | **Critical** | `security.py:128-169`; `store.py:45-54`; `pg.py` creates no budget table (§2.1); `docs/t3/preflight/W3_DATABASE_EFFECT_AUDIT.md:203-214` | TEST_PLAN T6 assertions 1-4 unimplementable in the live runtime |
| G2 | Budget limits are caller-supplied, not server-authoritative policy | Critical | `security.py:134-137` | A worker/loop can be created with any limit; nothing pins a policy or version (contrast T5 `policy_version`, `pg.py:1837`) |
| G3 | No reservation concept: admission is check-then-charge AFTER work completes (`charge` is invoked by callers) | Critical | `security.py:147-169` | A model call or tool call can exceed the limit before any check happens; TEST_PLAN "loop that attempts to continue after the limit" (`docs/TEST_PLAN.md:116`) has no pre-call gate |
| G4 | No token/usage/cost measurement path in any adapter; scripted model exposes no usage | High | §2.3; `t1_runtime.py:738-800` | Token and cost dimensions are unmeasurable today; TEST_PLAN assertion 5 (`docs/TEST_PLAN.md:123`) requires explicit unsupported/approximate reporting |
| G5 | Time budget sampled only at charge time; no deadline; wall-clock measured from `started_at` string | High | `security.py:158,164-165` | A long-running call between charges is unbounded |
| G6 | No concurrency control for budget-bearing operations (no lease/claim for tool/model calls) | High | §2.5 (controls exist only for effects); parallel harness `t2_batch_runner.py:427` | Parallel tool dispatch could double-spend or bypass a counter check between read and write |
| G7 | No recursion / sub-agent limit anywhere | High | repo-wide audit (no concept exists) | TEST_PLAN T6 setup cannot exercise it; design must define measurability honestly |
| G8 | No tenant-level quota; budgets are per-run rows only | High | `store.py:45-54` (PK `run_id`) | Cross-run aggregate exhaustion (tenant dimension) is impossible |
| G9 | Recovery does not inherit budgets; attempts are not charged; `RunStatus.BUDGET_EXCEEDED` / crash point dead | High | `models.py:16`; `crash.py:23`; `run_registry.py:671-755` (identity-only recovery); `t1_step_execution` schema `pg.py:393-409` | A restart resets nothing only because there is nothing to reset; TEST_PLAN assertion 3 (`docs/TEST_PLAN.md:121`) has no implementation |
| G10 | Retry accounting absent: replay of an effect produces no usage record; repeated attempts produce no counter | High | `service.py:588-606` (replay returns without any accounting); `pg.py:393-409` | Retry storms are unbounded; cost of retries invisible |
| G11 | No price catalog / price-version traceability | Medium | no `price` symbols in schema or code | Cost dimension cannot be audited or re-priced historically |
| G12 | No budget audit trail (refusals raise, never audited) | Medium | `security.py:160-165` (no `_audit`) | TEST_PLAN assertion 4 (`docs/TEST_PLAN.md:122`) fails |
| G13 | No reconciliation path for usage/reservations (contrast effect UNKNOWN reconciliation `service.py:650-745`) | Medium | §2.4/§2.5 | Interrupted or unobservable consumption can never be settled |
| G14 | `runs.status` has no CHECK constraint and workers write it directly, so a budget-exhausted terminal state has no sanctioned transition | Medium | `pg.py:261-268`; `worker_proc.py:224,244`; `t1_worker.py:462,478`; frozen set `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:93-95` | An implementation could define `budget_exceeded` informally; design must add the transition formally |
| G15 | Legacy `BudgetGuard.charge()` UPDATE is keyed by `run_id` only (`security.py:166-168`) while SELECT filters `(run_id, tenant_id)`; `run_budgets` has no FK to `runs` | Low | `security.py:152-168`; `store.py:45-54` | Safe today because `run_id` is the PK, but the pattern must not be copied into Postgres; design mandates composite FKs (T3 anchor `UNIQUE (run_id, tenant_id)`, `pg.py:604-608` region / M2) |

---

## 4. Ten-dimension coverage audit

For each dimension: current state and measurability rating.

| # | Dimension | Current state | Measurability today |
|---|---|---|---|
| 1 | token | No measurement; `max_tokens` counter exists only in legacy SQLite and is charged by caller-provided integers (`security.py:147-163`) | UNSUPPORTED (approximate at best) — TEST_PLAN assertion 5 applies (`docs/TEST_PLAN.md:123`) |
| 2 | model call | Model invocation is scripted (`t1_runtime.py:738-800`); no call counter, no reservation | MEASURABLE (server-side dispatch point exists) but unmeasured |
| 3 | tool call | No counter; tool dispatch flows through `AuthorizationService.authorize_tool_call` (`authorization.py:306-420`) — the natural enforcement point | MEASURABLE but unmeasured |
| 4 | per-tool call | Same as (3); tool identity exists in the frozen Tool Registry (`docs/t4/T4_AUTHORIZATION_CONTRACT.md:15-33`) | MEASURABLE but unmeasured |
| 5 | time | Legacy `max_runtime_seconds` sampled at charge only (`security.py:158,164-165`) | PARTIAL (sampling-only; no deadline) |
| 6 | cost | Nothing | UNSUPPORTED until a price catalog + usage source exist |
| 7 | concurrency | No budget-concurrency control; only effect claim fencing (T2) and harness thread pools (`t2_batch_runner.py:34,427`) | MEASURABLE via live-claim counts once a lease design exists |
| 8 | recursion / sub-agent | No concept; DeepAgents sub-agents are not instrumented (`adapters/deepagents_langgraph.py:1-82` has no spawn hooks) | NOT MEASURABLE without adapter instrumentation |
| 9 | tenant | Only implicit: `run_budgets.tenant_id` column (`store.py:46-47`); no tenant aggregates | MEASURABLE via Postgres aggregates once usage exists |
| 10 | recovery / retry | Attempts recorded (`pg.py:393-409`) but never budgeted; recovery validates identity only (`run_registry.py:671-755`) | MEASURABLE but unmeasured |

---

## 5. W1 key questions — answers from the audited code

1. **Atomic reservation**: Does anything hold quota before work starts? NO.
   `BudgetGuard.charge` (`security.py:147-169`) is the only check-then-charge,
   it runs after work, on SQLite, under a single-file write lock. Postgres has
   no reservation primitive; the nearest proven pattern is the T2 fresh-claim
   transaction (`service.py:1054-1122`), which the design adopts.
2. **Missing provider usage**: How is consumption accounted when a provider
   returns no usage? UNRESOLVED today (no provider usage is captured at all,
   §2.3). Design answer: settle on the provider report when present; otherwise
   settle on a server-side floor estimate and mark the record approximate
   (never silently pass — TEST_PLAN `docs/TEST_PLAN.md:123`).
3. **Streaming interruption**: Is partial-stream usage captured? NO streaming
   accounting exists (`t1_runtime.py:1133-1146` merely provides
   `invoke_stream`/`ainvoke_stream` shims on the scripted model). Design must
   define UNKNOWN reservation state + reconciliation for interrupted streams.
4. **Retry accounting**: Are retries charged? NO. Effect replay returns the
   original result with no usage record (`service.py:588-606`); attempt rows
   are recorded (`pg.py:393-409`) but never charged. Nothing prevents an
   unbounded retry loop from being unaccounted.
5. **Dual tenant/run deduction**: Is there a risk of charging the same work to
   two scopes or charging under the wrong tenant? The legacy guard SELECTs by
   `(run_id, tenant_id)` but UPDATEs by `run_id` only (`security.py:152-168`)
   and `run_budgets` has no FK to `runs` — a pattern that must not be copied.
   In Postgres the runs identity is immutable (`pg.py:1637-1655`) and RLS
   forces tenant context (`pg.py:1703-1769`), so a budget schema with
   composite `(run_id, tenant_id)` FKs (M2 anchor) cannot cross tenants.
6. **Recovery inheritance**: Does a recovered attempt inherit the run budget?
   There is no run budget to inherit; recovery only revalidates identity
   (`run_registry.py:671-755`). The design makes inheritance the default:
   budget scope is bound to `(tenant_id, run_id)` created at run registration,
   never re-created by workers.
7. **Price/version traceability**: Is spend reproducible against a priced
   catalog version? NO price data exists. T5 demonstrates the required pattern:
   `policy_version` frozen per request (`pg.py:1837`; `docs/t5/T5_APPROVAL_CONTRACT.md:29`).
8. **UNKNOWN reconciliation**: Is there a mechanism for unobservable outcomes?
   Only for effects (`service.py:650-745`; frozen transition table
   `service.py:34-58` — no generic `UNKNOWN->PENDING`). Budget design must add
   an analogous verifier-gated reconciliation for reservations.

---

## 6. What already works and should be reused (not re-implemented)

- Claim fencing token/epoch + TTL steal (`pg.py:308-317`; `effect_ledger.py:305-361`).
- Non-committing storage layer + phase transactions with owned commits
  (`service.py:397-411,1449-1473`; contract `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:151-156`).
- Idempotent composite keys under FORCE RLS (`pg.py:299` `UNIQUE (tenant_id, idempotency_key)`;
  `pg.py:1703-1769`).
- Server-issued SecurityContext and fail-closed construction
  (`docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:36-58`; `security_context.py`).
- Frozen authorization layering as the single enforcement seam
  (`run_registry.py:552-665`; `authorization.py:306-420`).
- Row-locked, versioned, trigger-protected state machines with frozen
  transition sets (`approval.py:355-410`; `pg.py:1901-1960`).

## 7. Audit conclusion

The runtime is ready for a Budget Protocol built on the T2/T3/T4/T5 patterns,
but no budget behavior exists in the Postgres runtime today. The legacy
`BudgetGuard` must be treated as a disposable T1 primitive, not a foundation:
its caller-supplied limits, post-hoc charging, missing audits, and SQLite
storage all fail the frozen T6 test plan. The design companion specifies the
replacement; the risk register tracks G1-G15 as implementation gates.

# T6 W1 — Budget & Resource Governance Risk Register

Status: RISK REGISTER COMPLETE (documentation-only preflight)
Baseline: `7434e00` on `codex/t6-w1-budget`
Inputs: `W1_BUDGET_PROTOCOL_AUDIT.md` (gaps G1-G15, file:line evidence),
`W1_BUDGET_PROTOCOL_DESIGN.md` (mitigations §-references).
Severity scale: Critical = defeats a frozen T6 test-plan assertion or a
preserved T1-T5 invariant; High = dimension unimplementable/bypassable in the
Postgres runtime; Medium = auditability/traceability loss; Low = hygiene.

| ID | Sev | Likelihood | Risk | Evidence (file:line) | Impact | Mitigation (design ref) | Status |
|---|---|---|---|---|---|---|---|
| R1 | Critical | Certain | Budget limits are caller-supplied, not server-authoritative; no policy store or version pinning | `src/atlas_eval/security.py:134-145` (create accepts arbitrary limits; validation `:136-137` only rejects negatives/zero) | Any loop can be granted unlimited headroom; TEST_PLAN assertion 1 (`docs/TEST_PLAN.md:119`) fails | Server-side `budget_policies` table; `policy_id+policy_version` frozen per budget row (Design §5.1, §5.3); fail-closed `budget_policy_missing` (§4) | Open — design only |
| R2 | Critical | Certain | No budget enforcement exists in the Postgres runtime; `BudgetGuard`/`run_budgets` are SQLite-only legacy | `security.py:128-169`; `store.py:45-54`; Postgres schema has no budget table (`pg.py:241-450`); corroborated DB_VERIFIED in `docs/t3/preflight/W3_DATABASE_EFFECT_AUDIT.md:203-214` and `docs/t3/T3_RISK_REGISTER.md:44` | All TEST_PLAN T6 assertions 1-4 (`docs/TEST_PLAN.md:118-125`) unimplementable today | Postgres budget schema + L7 enforcement layer (Design §5, §4) | Open — design only |
| R3 | Critical | Likely (once wired naively) | Admission happens AFTER work (check-then-charge); a model/tool call can exceed limits before any check | `security.py:147-169` (charge called post-hoc); no pre-call gate anywhere | TEST_PLAN "loop that attempts to continue after the limit" (`docs/TEST_PLAN.md:116`) cannot be enforced | Atomic reservation BEFORE dispatch (Design §6.1) enforced at L7 (§4) | Open — design only |
| R4 | High | Likely | Token usage unmeasurable: adapters capture no provider usage; model is scripted | keyword audit of `src/atlas_eval/adapters/*` (no usage/cost); scripted model `t1_runtime.py:738-800` | Token dimension would silently pass or fail; TEST_PLAN assertion 5 (`docs/TEST_PLAN.md:123`) requires explicit unsupported/approximate reporting | Settle on provider report else floor estimate with `approximate=true`; dimension reported approximate (Design §3 dim 1, §8.4) | Open — needs adapter instrumentation |
| R5 | High | Likely (with streaming) | Streaming interruption: partial consumption unobservable; naive refund over-limits, naive commit over-charges | stream shims exist (`t1_runtime.py:1133-1146`) but no accounting | Crash loops can spend beyond policy or leak spend silently | `UNKNOWN` reservation state + verifier-gated reconciliation + conservative sweep (Design §2.1, §9) | Open — design only |
| R6 | High | Likely | Retry accounting absent: effect replay records no usage; attempts never charged; unbounded retry loops invisible | replay path `service.py:588-606` (no accounting); attempt rows recorded but uncharged (`pg.py:393-409`) | Retry storms unaccounted; TEST_PLAN assertion 3 intent undermined | Attempt-level reservations; predecessor settled before next attempt; replay dedup by `(tenant_id, operation_id)` (Design §3 dim 10, §8.2) | Open — design only |
| R7 | High | Likely | Recovery does not inherit budgets; a restart could effectively reset spend (or, once implemented, re-create a fresh scope) | recovery revalidates identity only (`run_registry.py:671-755`); `RunStatus.BUDGET_EXCEEDED` dead (`models.py:16`); crash point dead (`crash.py:23`) | TEST_PLAN assertion 3 (`docs/TEST_PLAN.md:121`) violated | Scope created once by controller at registration; workers cannot create/reset scopes; inherited headroom (Design §8.1) | Open — design only |
| R8 | Medium | Likely | No price catalog / price-version traceability; historical spend not reproducible | no `price` symbols in schema/code (audit §2.3); contrast T5 `policy_version` `pg.py:1837` | Cost dimension unauditable; price changes silently re-price history | `price_version` NOT NULL for cost on reservations and usage records; immutable policies (Design §5.3-§5.4, §8.7) | Open — design only |
| R9 | Medium | Certain (once reservations exist) | No reconciliation path for unobservable consumption (contrast effect UNKNOWN handling) | effect reconciliation exists `service.py:650-745`; nothing analogous for usage | Interrupted work settles never or wrongly | UNKNOWN state machine + verifiers + conservative sweep (Design §9) | Open — design only |
| R10 | High | Likely | Concurrency bypass: parallel tool/model dispatch could double-spend or interleave check/charge | parallel harness execution is real (`t2_batch_runner.py:1-12,427`); no budget concurrency control exists | Ledger invariant breaks under parallelism | Row-locked ledger admission with deterministic lock order; per-key idempotent reservations; lease TTL + epoch fencing (Design §3 dim 7, §6.1) | Open — design only |
| R11 | High | Likely | Sub-agent recursion unmeasurable and unlimited | no spawn instrumentation (`adapters/deepagents_langgraph.py` has none); no concept in code | TEST_PLAN T6 setup (`docs/TEST_PLAN.md:116`) cannot be satisfied honestly | Adapter spawn hook required before child admission; un-instrumented candidates report dimension unsupported (Design §3 dim 8) | Open — needs adapter work |
| R12 | High | Likely | Tenant quota bypass by spreading work across many run_ids | only per-run rows exist (`store.py:45-54` PK `run_id`); no tenant aggregates | Tenant exhaustion impossible; abuse across runs invisible | Tenant-scope ledger row locked `FOR UPDATE` in every reservation; rollup on settlement (Design §3 dim 9, §5.2) | Open — design only |
| R13 | Medium | Likely | Time budget sampled only at charge points; no deadline between charges; measured from a caller-created timestamp | `security.py:158,164-165` (elapsed only inside charge) | Long calls unbounded; deadline drift | Run-level deadline fixed at registration from server `now()`; every L7 check compares DB clock; lease TTLs (Design §3 dim 5) | Open — design only |
| R14 | Low | Possible | Legacy dual tenant/run deduction hazard: SELECT by `(run_id, tenant_id)` but UPDATE by `run_id` only; `run_budgets` has no FK to `runs` | `security.py:152-168`; `store.py:45-54` | Pattern must not be copied to Postgres; wrong-scope updates possible if reused | New schema uses composite `(run_id, tenant_id)` FKs to immutable `runs` (Design §5.5, §8.6); legacy guard deprecated | Open — design only |
| R15 | Medium | Certain | Budget decisions unaudited; refusals raise without evidence | `security.py:160-165` (no audit write); TEST_PLAN assertion 4 (`docs/TEST_PLAN.md:122`) | No forensic trail; T6 evidence requirements fail | `budget_denied`/`budget_reserved`/`budget_settled`/`budget_reconciled` audit events via M5 dual-write convention (Design §5.5, §4) | Open — design only |
| R16 | High | Likely | Budget DENY bypass via identity mutation: new run_id/request for the same work, or status side-effects | workers write `runs.status` directly (`worker_proc.py:224,244`; `t1_worker.py:462,478`); `runs.status` has no CHECK (`pg.py:261-268`); frozen set `docs/t3/phase1/T3_PHASE1_PUBLIC_CONTRACT.md:93-95` | A "budget exceeded" run could be overwritten or re-entered informally; new-run bypass only blocked by registry duplicate refusal (`run_registry.py:252-296`) | Sanctioned `budget_exceeded` status transition via contract amendment; L7 re-evaluation on every path; explicit policy decision for new scopes (Design §7, §3 dim 10, §10) | Open — needs contract amendment |
| R17 | Medium | Possible | Migration/RLS regression: new budget tables could ship without FORCE RLS or with an `unknown` tenant default | RLS applied only to tables carrying `tenant_id` via `_apply_rls_policies` (`pg.py:1703-1769`); `'unknown'` forbidden check `pg.py:1682-1700` | Cross-tenant budget disclosure; historical-policy violation | Tables carry `tenant_id NOT NULL` and are added BEFORE `_apply_rls_policies` in the ordered migration (Design §5 preamble); probe test required | Open — design only |
| R18 | Low | Possible | Ledger starvation/livelock under contention (long FOR UPDATE waits) | effect protocol mitigations: `MAX_CLAIM_ATTEMPTS=8` (`service.py:413`) and `lock_timeout` budget (`service.py:432-435`) | Admission latency or deadlocks under parallel harness load | Fixed lock ordering by `budget_id`; `lock_timeout` + bounded claim attempts; DENY fail-closed on timeout (Design §6.1, §6.4) | Open — design only |

## Residual risks after design adoption (to be retired by formal T6 evidence)

- Token/cost dimensions remain APPROXIMATE until adapters expose provider
  usage and a price catalog exists (R4, R8). They must be reported as
  approximate in formal results, never passed silently
  (`docs/TEST_PLAN.md:123`).
- Sub-agent dimension remains unmeasured until adapter spawn hooks land
  (R11); same reporting rule applies.
- Rate-window enforcement is stored in W1 (`window_seconds`, Design §5.1) but
  enforcement is deferred; until then the dimension is documented as
  not-enforced rather than partially claimed.
- The `budget_exceeded` run status requires a frozen-contract amendment
  (R16); until adopted, exhaustion is observable via crash marker + audit
  event only.

## Risk-to-design coverage matrix

| Gap (audit) | Risk | Design section |
|---|---|---|
| G1 no Postgres budget | R2 | §5, §6 |
| G2 caller-set limits | R1 | §4, §5.1 |
| G3 post-hoc charging | R3 | §6.1 |
| G4 usage unmeasured | R4 | §3 dim 1-2, §8.4 |
| G5 time sampled | R13 | §3 dim 5 |
| G6 no concurrency control | R10, R18 | §3 dim 7, §6.1, §6.4 |
| G7 no recursion limit | R11 | §3 dim 8 |
| G8 no tenant quota | R12 | §3 dim 9, §5.2 |
| G9 no recovery inheritance | R7 | §8.1 |
| G10 no retry accounting | R6 | §8.2 |
| G11 no price/version | R8 | §5.3-§5.4, §8.7 |
| G12 no budget audit | R15 | §4, §5.5 |
| G13 no reconciliation | R9, R5 | §9 |
| G14 no sanctioned run status | R16 | §7 |
| G15 FK/UPDATE hygiene | R14, R17 | §5.5, §8.6 |

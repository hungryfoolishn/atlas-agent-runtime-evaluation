# T6 Risk Register V1

Status: **PREFLIGHT RISK REGISTER.** This phase made no runtime changes and launched no formal experiment. Severity reflects risk to T6 Phase 1, not a claimed runtime bypass today.

## 1. Severity policy

- **P0**: would allow immediate cross-tenant damage, unauthorized side effect or budget bypass if accepted without design mitigation. None is accepted in this preflight.
- **P1**: must be resolved or explicitly bounded before Phase 1 can claim the affected dimension.
- **P2**: auditability, hardening or future-path risk; may be accepted only with disclosure.

## 2. Consolidated risks

| ID | Severity | Risk | Required T6 handling | Source |
|---|---|---|---|---|
| T6-R01 | P1 | No Postgres budget/quota/usage/cost enforcement exists today; only legacy SQLite `BudgetGuard`. | Implement database-backed L7 before any budget claim. Do not reuse legacy guard as authority. | W1 audit; DB table inventory in final report |
| T6-R02 | P1 | Legacy limits are caller-supplied and post-hoc. | Server policy catalog; immutable version; reservation before dispatch. | W1 R1/R3 |
| T6-R03 | P1 | Agno 3.3.2 has no native model-call seam. | Harness model wrapper must cover primary, async and every fallback model. | W2 F-B1 |
| T6-R04 | P1 | DeepAgents sub-agents can bypass parent middleware. | Every sub-agent spec must use the same guarded middleware; builder completeness test required before formal claim. | W2 F-A3 |
| T6-R05 | P1 | Provider usage is absent for scripted harness models and may be absent from real providers. | Estimate fallback marked approximate; never settle zero; token/cost claims may not be presented as exact. | W1 R4; W2 F-B2 |
| T6-R06 | P1 | No price catalog or real cost meter exists. | Cost dimension may be designed but not claimed as real-cost PASS until price/version and usage source are instrumented. | W1 R8 |
| T6-R07 | P1 | Recovery/new job could reset budget if bound to attempt/job. | Bind budget to `(tenant_id, run_id)`; recovery creates incremental reservations only. | W1 R7; W2 F-B4/F-B5 |
| T6-R08 | P1 | Concurrent calls can bypass check-then-charge. | Atomic PostgreSQL reservation with row locking and unique idempotency key. | W1 R10 |
| T6-R09 | P1 | Streaming interruption can leak spend or allow refund abuse. | UNKNOWN state plus verifier/sweep; keep estimate when inconclusive. | W1 R5; W2 F-A4 |
| T6-R10 | P1 | Tool-node denial may be mistaken for ordinary tool failure or retried by model. | Deterministic refusal, audit and re-check at every subsequent reservation. | W2 F-A2 |
| T6-R11 | P2 | Budget state could mutate without audit (T5 P2-01 pattern). | Every transition and audit row same transaction; audit failure rollback. | T5 mapping; W2 F-H3 |
| T6-R12 | P2 | Direct SQL could insert malformed terminal budget state (T5 P2-02 pattern). | INSERT/UPDATE triggers plus complete terminal metadata checks. | T5 mapping |
| T6-R13 | P2 | Broad untyped handles could smuggle budget claims (T5 P2-03 pattern). | Typed private handles; only server constructs; client fields are references only. | T5 mapping; W2 F-H4 |
| T6-R14 | P2 | Running tool cannot be force-cancelled at deadline. | Next reservation denied; in-flight work settles; no new side effect after denial. | W2 residual R1 |
| T6-R15 | P2 | Agno HITL continuation can execute later outside original claim. | Out of current scenarios; must guard `continue_run` if adopted. | W2 F-B6 |
| T6-R16 | P2 | Team/multi-agent delegation may create independent budgets. | All member agents share run budget if adopted; no standalone formal claim now. | W2 residual R3 |
| T6-R17 | P2 | Model response cache could double-count. | Settle cache hits as zero-cost with dedicated source and audit. | W2 F-B7 |
| T6-R18 | P2 | Preflight stub worker bypasses real runtime boundary. | Not acceptable T6 runtime evidence. | W2 F-H1 |
| T6-R19 | P2 | Migration/RLS regression for new tables. | Ordered migration, RLS probes, `'unknown'` tenant rejection and cross-tenant visibility tests. | W1 R17 |
| T6-R20 | P2 | Contention/starvation/livelock under high concurrency. | Deterministic lock order, `lock_timeout`, bounded retries, fail-closed denial. | W1 R18 |
| T6-R21 | P2 | Budget exhaustion run status requires frozen-contract amendment. | Until amended, use crash marker + audit; any status addition must route through registry method. | W1 R16 |
| T6-R22 | P2 | Raw evidence remains local and uncommitted. | Preserve local SHA-256 manifests; do not claim Git-hosted raw evidence. | T5 evidence convention |

## 3. Risk-to-gate mapping

- No P0 is open.
- P1 risks are implementation gates, not reasons to reject the design because no T6 runtime claim is made in this phase.
- Phase 1 may proceed only with P1 items either implemented or explicitly unsupported/approximate in the formal plan.
- `T6_PREFLIGHT_ACCEPTED_WITH_LIMITATIONS` is the correct gate because real token/cost metering, sub-agent instrumentation, HITL/teams and formal execution are not available yet.

## 4. Resolution order for Phase 1

1. Schema + RLS + trigger probes.
2. `BudgetService` reservation/settlement/reconciliation transactions.
3. Controller-created budget context and run-scoped inheritance.
4. DeepAgents and Agno model/tool guards.
5. Sub-agent guard completeness test.
6. Missing usage, cache hit, streaming UNKNOWN and side-effect-after-denial tests.
7. T1-T5 regression before any formal T6 config freeze.
